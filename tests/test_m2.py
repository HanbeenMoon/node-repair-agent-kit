import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from nrk.executor import MAX_REQUEST, Case, CodeApproval, Executor, Web
from nrk.gateway import project_read
from nrk.playbooks import assess
from nrk.rpc import Lnd, WRITE_GUARD


class FakeApproval(CodeApproval):
    def issue(self):
        return "test-confirmation"


def test_case_proposal_and_approval_are_bound(tmp_path):
    now = 0
    service = Executor(tmp_path, None, None, {}, approval=FakeApproval(),
                       clock=lambda: now)
    case = service.cases["case"] = Case(42, None, 1, "x" * 43, b"key")
    identifier, session = service.authorized(case.token)
    assert identifier == "case" and case is session
    proposal = {"case_id": "case", "template": "enable_core_network", "params": {},
                "rationale": "네트워크를 다시 켭니다."}
    with pytest.raises(ValueError):
        service.propose("case", case, {**proposal, "case_id": "other"})
    service.propose("case", case, proposal)
    assert service.prepare("case")["code"] == "test-confirmation"
    with pytest.raises(PermissionError):
        service.confirm("case", "incorrect")
    with pytest.raises(ValueError):
        service.propose("case", service.active("case"), {**proposal, "rationale": "replaced"})
    now = 2
    with pytest.raises(PermissionError):
        service.authorized(case.token)



@pytest.mark.parametrize("oversized", [False, True], ids=["slow", "oversized"])
def test_invalid_approval_body_does_not_delay_revoke(tmp_path, oversized):
    reading = threading.Event()
    release = threading.Event()
    revoked = []
    response_status = []

    def read_body(_length):
        reading.set()
        if oversized:
            pytest.fail("oversized body should be rejected before reading")
        if not release.wait(3):
            raise TimeoutError
        return b""

    service = Executor(tmp_path, SimpleNamespace(revoke=revoked.append), None, {})
    service.cases["case"] = Case(42, None, float("inf"), "x" * 43, b"key")
    handler = Web.__new__(Web)
    handler.path = "/approve/case"
    handler.server = SimpleNamespace(service=service, is_approval=True)
    handler.headers = {"Content-Length": str(MAX_REQUEST + 1 if oversized else 10)}
    handler.request = SimpleNamespace(settimeout=lambda _: None)
    handler.rfile = SimpleNamespace(read1=read_body, read=read_body)
    handler.wfile = BytesIO()
    handler.send_response = response_status.append
    handler.send_header = lambda *_: None
    handler.end_headers = lambda: None

    with ThreadPoolExecutor(max_workers=2) as workers:
        approval = workers.submit(handler.do_POST)
        try:
            if oversized:
                approval.result(timeout=1)
                assert not reading.is_set()
            else:
                assert reading.wait(1)
            revoke = workers.submit(service.checked, "operator", "control",
                                    lambda: service.operator({"op": "revoke", "case_id": "case"}))
            assert revoke.result(timeout=1) == {"폐기": True}
            assert revoked == [42]
            if not oversized:
                assert not approval.done()
        finally:
            release.set()
        approval.result(timeout=1)
    assert response_status == [400]


def test_approval_body_deadline_is_total(monkeypatch):
    import nrk.executor as executor

    handler = Web.__new__(Web)
    handler.headers = {"Content-Length": "3"}
    handler.rfile = BytesIO(b"a")
    timeouts = []
    handler.request = SimpleNamespace(settimeout=timeouts.append)
    elapsed = iter((0, 0, executor.BODY_TIMEOUT))
    monkeypatch.setattr(executor.time, "monotonic", lambda: next(elapsed))
    with pytest.raises(TimeoutError):
        handler.read_body()
    assert handler.rfile.tell() == 1


def test_pseudonyms_are_stable_only_within_case():
    private = {"identity_pubkey": "raw-node", "block_height": 4, "synced_to_chain": True,
               "uris": ["raw-node@internal.onion:1", "raw-node@10.0.0.1:2"],
               "alias": "untrusted text"}
    first = project_read("GetInfo", private, b"1")
    assert first == project_read("GetInfo", private, b"1")
    assert first["node"] != project_read("GetInfo", private, b"2")["node"]
    encoded = json.dumps(first)
    for value in ("raw-node", "internal.onion", "10.0.0.1", "untrusted text"):
        assert value not in encoded


def test_mainnet_and_unlisted_owner_routes_refuse_before_credentials(monkeypatch):
    lnd = Lnd("https://127.0.0.1:1", Path("missing"), Path("missing"))
    monkeypatch.setattr(Lnd, "network", lambda _: "mainnet")
    with pytest.raises(ValueError, match=WRITE_GUARD):
        lnd.owner("POST", "/v1/peers")
    with pytest.raises(ValueError, match="허용되지 않은"):
        lnd.owner("DELETE", "/v1/channels/anything")
    with pytest.raises(ValueError, match="regtest"):
        lnd.owner("POST", "/v2/invoices/hodl")
    with pytest.raises(ValueError, match=WRITE_GUARD):
        lnd.bake(1, 1, Path("missing"), ["GetInfo"])


def test_playbooks_distinguish_peer_and_pending_faults():
    outputs = {
        "getblockchaininfo": {"blocks": 10, "headers": 11, "initialblockdownload": True},
        "getnetworkinfo": {"networkactive": False, "connections": 0},
        "GetInfo": {"synced_to_chain": False, "block_height": 9},
        "ListChannels": {"channels": [{"active": False, "remote_pubkey": "known"}]},
        "ListPeers": {},
        "PendingChannels": {"waiting_close_channels": [{}]},
    }
    node = SimpleNamespace(read=outputs.__getitem__)
    report = assess(node, node, registered_peer="known@example:9735")
    assert report["core_sync"]["repair"] == "enable_core_network"
    assert report["inactive_channels"]["repair"] == "reconnect_peer"
    assert report["pending_channels"]["counts"]["waiting_close_channels"] == 1
    assert not any(result["success"] for result in report.values())
    outputs["ListPeers"] = {"peers": [{"pub_key": "known"}]}
    assert assess(node, node)["inactive_channels"]["connected_peer"] == 1


def test_mcp_stdio_exposes_only_read_and_proposal_tools():
    import sys

    async def probe():
        params = StdioServerParameters(command=str(Path(sys.executable).parent / "nrk-mcp"),
                                       env={"NRK_CONFIG": "/does-not-exist.json"})
        async with stdio_client(params) as (source, sink):
            async with ClientSession(source, sink) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert {tool.name for tool in tools.tools} == {
                    "node_health", "lightning_summary", "case_card", "helper_proposal",
                    "repair_playbooks", "request_repair", "repair_status", "request_help",
                }
                result = await session.call_tool("node_health")
                assert not result.isError
                data = result.structuredContent or json.loads(result.content[0].text)
                assert "오류" in data

    asyncio.run(probe())
