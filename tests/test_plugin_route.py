"""Plugin repair route: agent asks, owner decides, executor runs once and re-reads."""
import base64
import json
import os
import socket
import time
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from nrk import server as mcp_tools
from nrk.executor import (APPROVE_AT, FAILURE, NOT_OBSERVED, AgentServer, Case, CodeApproval,
                          Executor, Refused, Web)
from nrk.gateway import pseudonym
from nrk.repair import DENIED
from nrk.rpc import RPCError

KEY = "02" + "a" * 64
OLD = "127.0.0.1:20002"
NEW = "127.0.0.1:20003"
ADDRESS = f"{KEY}@{OLD}"


@dataclass
class FakeLnd:
    good_host: str = OLD
    connected: bool = True
    active: bool = True
    read_mac: object = None
    admin_mac: object = None
    writes: list = field(default_factory=list)

    def require_test_network(self):
        return "regtest"

    def read(self, name, helper=False):
        return {
            "GetInfo": {"synced_to_chain": True, "block_height": 100, "version": "0.18.0-beta",
                        "identity_pubkey": "03" + "b" * 64},
            "ListChannels": {"channels": [{"channel_point": "ab" * 32 + ":0", "remote_pubkey": KEY,
                                           "active": self.active, "local_balance": "1"}]},
            "PendingChannels": {"total_limbo_balance": "0"},
            "WalletBalance": {"total_balance": "0"},
            "ListPeers": {"peers": [{"pub_key": KEY}] if self.connected else []},
        }[name]

    def owner(self, method, path, body=None):
        self.writes.append((method, path))
        if path == "/v1/channels/backup":
            return {"multi_chan_backup": {"multi_chan_backup": base64.b64encode(b"scb").decode()}}
        if path == "/v1/peers" and body["addr"] == {"pubkey": KEY, "host": self.good_host}:
            self.connected = self.active = True
            return {}
        raise RPCError("LND 주인 작업", 500)

    def revoke(self, root_id):
        self.writes.append(("DELETE", root_id))


class FakeCore:
    def __init__(self, active=False, peers_after=1):
        self.active, self.peers, self.peers_after = active, int(active), peers_after
        self.enabled = 0

    def read(self, method):
        if method == "getblockchaininfo":
            return {"chain": "regtest", "blocks": 100, "headers": 100, "pruned": False}
        return {"networkactive": self.active, "connections": self.peers, "version": 290000}

    def enable_network(self):
        self.enabled += 1
        self.active, self.peers = True, self.peers_after


class FakeApproval(CodeApproval):
    def issue(self):
        return "test-confirmation"


def executor(tmp_path, lnd=None, core=None, now=None):
    clock = now if now is not None else (lambda: 0)
    service = Executor(tmp_path, lnd or FakeLnd(), core or FakeCore(),
                       {"registered_peer": ADDRESS}, approval=FakeApproval(), clock=clock)
    service.verify_seconds = 0
    return service


def propose(service, template="enable_core_network", rationale="새 블록을 받지 못합니다."):
    return service.agent({"op": "propose", "template": template, "rationale": rationale})


def private_values(text):
    return [value for value in (KEY, OLD, NEW, "test-confirmation") if value in text]


def test_agent_repair_runs_once_then_verifies(tmp_path):
    core = FakeCore()
    service = executor(tmp_path, core=core)
    proposed = propose(service)
    assert proposed["step"] == "awaiting_approval" and proposed["approve_at"] == APPROVE_AT
    assert core.enabled == 0 and not core.active
    case_id = proposed["case_id"]
    result = service.decide(case_id, True)
    assert core.enabled == 1
    assert result["step"] == "resolved" and result["verification"]["pass"] is True
    rows = result["verification"]["checks"]
    assert [row["label"] for row in rows][:2] == ["네트워크", "연결된 피어 수"]
    assert rows[0]["before"] == "꺼짐" and rows[0]["after"] == "켜짐"
    assert result["verification"]["checked_at"] > 0
    # A second decision never executes again, approve or reject.
    assert service.decide(case_id, True)["step"] == "resolved"
    assert service.decide(case_id, False)["step"] == "resolved"
    assert core.enabled == 1 and service.records[case_id]["executions"] == 1
    assert service.agent({"op": "status", "case_id": case_id})["step"] == "resolved"
    log = (tmp_path / "audit.jsonl").read_text()
    assert log.count('"result": "executed"') == 1 and '"result": "proposed"' in log


def test_reject_changes_nothing(tmp_path):
    lnd, core = FakeLnd(connected=False, active=False), FakeCore()
    service = executor(tmp_path, lnd, core)
    case_id = propose(service, "reconnect_peer")["case_id"]
    result = service.decide(case_id, False)
    assert result["step"] == "rejected" and "바뀌지 않았습니다" in result["note"]
    assert service.decide(case_id, True)["step"] == "rejected"
    assert lnd.writes == [] and core.enabled == 0


def test_agent_cannot_pass_parameters_or_other_templates(tmp_path):
    core = FakeCore()
    service = executor(tmp_path, core=core)
    with pytest.raises(Refused, match="인자"):
        service.agent({"op": "propose", "template": "enable_core_network",
                       "rationale": "이유", "params": {}})
    with pytest.raises(Refused, match="인자"):
        service.agent({"op": "propose", "template": "reconnect_peer", "rationale": "이유",
                       "peer": "02" + "c" * 64 + "@10.0.0.1:9735"})
    for template in ("update_peer_address", "check_pending_open", "shell", 7):
        with pytest.raises(Refused):
            propose(service, template)
    for template in sorted(DENIED):
        with pytest.raises(Refused, match="차단"):
            propose(service, template)
    for rationale in ("", "   ", "가" * 401):
        with pytest.raises(Refused, match="이유"):
            propose(service, rationale=rationale)
    with pytest.raises(Refused):
        service.agent({"op": "decide", "case_id": "x", "approve": True})
    assert service.records == {} and core.enabled == 0


def test_fault_must_be_observable_and_one_open_case(tmp_path):
    now = [0]
    core = FakeCore(active=True)
    service = executor(tmp_path, core=core, now=lambda: now[0])
    with pytest.raises(Refused, match=NOT_OBSERVED):
        propose(service)
    with pytest.raises(Refused, match=NOT_OBSERVED):
        propose(service, "reconnect_peer")  # peer connected, channel active
    core.active = False
    first = propose(service)["case_id"]
    with pytest.raises(Refused, match="진행 중"):
        propose(service)
    with pytest.raises(Refused, match="진행 중"):
        service.agent({"op": "request_help", "amount_sat": 1000, "minutes": 5})
    now[0] = service.agent_seconds
    assert service.status(first)["step"] == "expired"
    assert service.decide(first, True)["step"] == "expired" and core.enabled == 0
    assert propose(service)["step"] == "awaiting_approval"


def test_recovered_before_execution_and_unresolved(tmp_path):
    core = FakeCore()
    service = executor(tmp_path, core=core)
    case_id = propose(service)["case_id"]
    core.active = True  # the owner switched it back on before deciding
    result = service.decide(case_id, True)
    assert result["step"] == "recovered_before_execution" and core.enabled == 0
    assert service.records[case_id]["executions"] == 0

    core = FakeCore(peers_after=0)
    service = executor(tmp_path, core=core)
    result = service.decide(propose(service)["case_id"], True)
    assert core.enabled == 1 and result["step"] == "unresolved"
    assert result["verification"]["pass"] is False
    assert [row["pass"] for row in result["verification"]["checks"][:2]] == [True, False]


def test_reconnect_target_is_registered_peer_and_status_leaks_nothing(tmp_path):
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    case_id = propose(service, "reconnect_peer")["case_id"]
    result = service.decide(case_id, True)
    assert result["step"] == "resolved"
    assert ("POST", "/v1/peers") in lnd.writes and lnd.writes.count(("POST", "/v1/peers")) == 1
    assert [row["label"] for row in result["verification"]["checks"]] == [
        "상대 연결", "같은 채널 활성 (내 노드)"]
    shown = json.dumps([result, service.agent({"op": "status", "case_id": case_id}),
                        propose_status_error(service)], ensure_ascii=False)
    assert private_values(shown) == []
    assert set(result) == {"case_id", "step", "template", "verification", "payout",
                           "cost_sat", "access_closed", "note"}


def propose_status_error(service):
    try:
        return service.agent({"op": "status", "case_id": "missing"})
    except Refused as exc:
        return str(exc)


def test_target_change_after_proposal_is_not_executed(tmp_path):
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    case_id = propose(service, "reconnect_peer")["case_id"]
    service.data["registered_peer"] = f"{KEY}@{NEW}"
    result = service.decide(case_id, True)
    assert result["step"] == "failed" and "대상" in result["note"]
    assert lnd.writes == []


def helper_case(service, case_id="case"):
    case = service.cases[case_id] = Case(42, None, float("inf"), "x" * 43, b"key")
    return case


def test_update_peer_address_registers_only_after_verification(tmp_path):
    lnd = FakeLnd(good_host=NEW, connected=False, active=False)
    service = executor(tmp_path, lnd)
    case = helper_case(service)
    proposal = {"case_id": "case", "template": "update_peer_address", "rationale": "상대 공지"}
    for bad in (f"{KEY}@{NEW}", "127.0.0.1", "127.0.0.1:99999", "bad host:1", ""):
        with pytest.raises(ValueError):
            service.propose("case", case, {**proposal, "params": {"address": bad}})
    with pytest.raises(ValueError):
        service.propose("case", case, {**proposal, "params": {"address": NEW, "key": KEY}})
    service.propose("case", case, {**proposal, "params": {"address": "127.0.0.1:20009"}})
    result = service.decide("case", True)
    assert result["step"] == "unresolved" and service.data["registered_peer"] == ADDRESS
    assert result["verification"]["checks"][-1]["after"] == "기존 주소 유지"
    assert service.decide("case", True)["step"] == "unresolved"  # proposal consumed
    service.propose("case", service.active("case"), {**proposal, "params": {"address": NEW}})
    overview = service.overview()
    assert overview[0]["by"] == "helper" and NEW in overview[0]["after"]
    result = service.decide("case", True)
    assert result["step"] == "resolved" and service.data["registered_peer"] == f"{KEY}@{NEW}"
    assert lnd.writes.count(("POST", "/v1/peers")) == 2
    assert private_values(json.dumps(result, ensure_ascii=False)) == []


def test_helper_confirm_records_verification(tmp_path):
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    case = helper_case(service)
    service.propose("case", case, {"case_id": "case", "template": "reconnect_peer",
                                   "params": {"peer": pseudonym(case.key, "node", KEY)},
                                   "rationale": "등록된 상대와 연결이 끊겼습니다."})
    code = service.prepare("case")["code"]
    service.confirm("case", code)
    deadline = time.monotonic() + 5
    while service.status("case")["step"] in ("executing", "verifying"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    status = service.status("case")
    assert status["step"] == "resolved" and status["verification"]["pass"]
    assert status["access_closed"] is False
    with pytest.raises(PermissionError):
        service.confirm("case", code)
    with pytest.raises(Refused):  # helper cases are not visible to the agent
        service.agent({"op": "status", "case_id": "case"})


class ReconnectingLnd(FakeLnd):
    """ConnectPeer to a bad host fails, but the peer comes back by another path."""

    def owner(self, method, path, body=None):
        try:
            return super().owner(method, path, body)
        finally:
            if path == "/v1/peers":
                self.connected = self.active = True


def test_failed_connect_keeps_the_old_address_even_if_the_peer_comes_back(tmp_path):
    lnd = ReconnectingLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    case = helper_case(service)
    service.propose("case", case, {"case_id": "case", "template": "update_peer_address",
                                   "params": {"address": "127.0.0.1:20009"},
                                   "rationale": "상대 공지"})
    result = service.decide("case", True)
    assert lnd.connected and service.data["registered_peer"] == ADDRESS
    assert result["step"] == "unresolved" and result["verification"]["pass"] is False
    assert result["verification"]["checks"][-1]["after"] == "기존 주소 유지"


def test_pending_proposal_is_what_the_owner_decides(tmp_path):
    lnd = FakeLnd(good_host=NEW, connected=False, active=False)
    service = executor(tmp_path, lnd)
    case = helper_case(service)
    proposal = {"case_id": "case", "template": "update_peer_address", "rationale": "상대 공지",
                "params": {"address": NEW}}
    service.propose("case", case, proposal)
    assert NEW in service.overview()[0]["after"]  # what the owner reviewed
    for swapped in ({**proposal, "params": {"address": "127.0.0.1:20009"}},
                    {**proposal, "template": "reconnect_peer",
                     "params": {"peer": pseudonym(case.key, "node", KEY)}}):
        with pytest.raises(Refused):
            service.propose("case", service.active("case"), swapped)
    assert NEW in service.overview()[0]["after"]
    assert service.decide("case", True)["step"] == "resolved"
    assert service.data["registered_peer"] == f"{KEY}@{NEW}"


def test_late_decision_cannot_approve_a_newer_proposal(tmp_path):
    # Round 1 fails (wrong host). The helper then proposes round 2. A decision that
    # names round 1, sent late or repeated, must not approve round 2.
    lnd = FakeLnd(good_host=NEW, connected=False, active=False)
    service = executor(tmp_path, lnd)
    case = helper_case(service)
    wrong = {"case_id": "case", "template": "update_peer_address", "rationale": "상대 공지",
             "params": {"address": "127.0.0.1:20009"}}
    service.propose("case", case, wrong)
    seen = service.overview()[0]["round"]
    assert seen == 1
    assert service.decide("case", True, round=seen)["step"] == "unresolved"
    service.propose("case", service.active("case"), {**wrong, "params": {"address": NEW}})
    assert service.overview()[0]["round"] == 2
    writes = len(lnd.calls) if hasattr(lnd, "calls") else None
    with pytest.raises(Refused):
        service.decide("case", True, round=seen)
    with pytest.raises(Refused):                      # the control socket demands the round
        service.operator({"op": "decide", "case_id": "case", "approve": True})
    with pytest.raises(Refused):
        service.operator({"op": "decide", "case_id": "case", "approve": True, "round": seen})
    assert service.status("case")["step"] == "proposed"
    assert service.data["registered_peer"] != f"{KEY}@{NEW}"
    if writes is not None:
        assert len(lnd.calls) == writes
    done = service.operator({"op": "decide", "case_id": "case", "approve": True, "round": 2})
    assert done["step"] == "resolved" and service.data["registered_peer"] == f"{KEY}@{NEW}"


def during_observe(service, at, action):
    """Run action inside the at-th node read of the case (1: before the write)."""
    observe, calls, seen = service._observe, [0], []

    def wrapped(arg):
        calls[0] += 1
        if calls[0] == at:
            try:
                seen.append(action())
            except Exception as exc:
                seen.append(exc)
        return observe(arg)

    service._observe = wrapped
    return seen


def reconnect(service, case):
    service.propose("case", case, {"case_id": "case", "template": "reconnect_peer",
                                   "params": {"peer": pseudonym(case.key, "node", KEY)},
                                   "rationale": "등록된 상대와 연결이 끊겼습니다."})


def test_revoke_after_approval_stops_the_write(tmp_path):
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    reconnect(service, helper_case(service))
    during_observe(service, 1, lambda: service.revoke("case"))
    result = service.decide("case", True)
    assert lnd.writes == [("DELETE", 42)] and result["step"] == "failed"
    assert service.records["case"]["executions"] == 0


class StubOffer:
    sats, verify_seconds, status = 500, 0, "invoice"

    def __init__(self):
        self.calls = []

    def baseline(self):
        self.calls.append("baseline")

    def cancel(self):
        self.calls.append("cancel")

    def hold(self):
        self.calls.append("hold")
        return True

    def finish(self, verified):
        self.calls.append("finish")
        return "paid" if verified() else "cancelled"


def test_revoke_during_verification_leaves_the_payment_to_the_result(tmp_path):
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    reconnect(service, helper_case(service))
    offer = service.offers["case"] = StubOffer()
    during_observe(service, 2, lambda: service.revoke("case"))
    result = service.decide("case", True)
    assert offer.calls[:3] == ["baseline", "hold", "finish"] and result["step"] == "paid"
    assert result["access_closed"] is True


def test_no_new_proposal_while_the_run_is_in_flight(tmp_path):
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    case = helper_case(service)
    reconnect(service, case)
    seen = during_observe(service, 2, lambda: reconnect(service, service.active("case")))
    result = service.decide("case", True)
    assert isinstance(seen[0], Refused)
    assert result["step"] == "resolved" and result["verification"]["pass"] is True


def call_web(service, method, path, body=b""):
    handler = Web.__new__(Web)
    handler.path = path
    handler.server = SimpleNamespace(service=service, is_approval=True)
    handler.headers = {"Content-Length": str(len(body))}
    handler.request = SimpleNamespace(settimeout=lambda _: None)
    handler.rfile = BytesIO(body)
    handler.wfile = BytesIO()
    status = []
    handler.send_response = status.append
    handler.send_header = lambda *_: None
    handler.end_headers = lambda: None
    getattr(handler, "do_" + method)()
    return status[0], handler.wfile.getvalue().decode()


def test_approval_page_shows_change_undo_cost_and_reject(tmp_path):
    lnd, core = FakeLnd(connected=False, active=False), FakeCore()
    service = executor(tmp_path, lnd, core)
    case_id = propose(service, "reconnect_peer")["case_id"]
    url = f"/approve/{case_id}"
    assert call_web(service, "GET", url)[0] == 403  # no code issued yet
    service.prepare(case_id)
    status, page = call_web(service, "GET", url)
    assert status == 200
    for text in ("상대 연결 끊김", "같은 채널 활성", "연결은 운영자가 끊을 수 있습니다",
                 "직접 수리 비용 0 sat", "이번 한 번 승인", "거절", "새 블록을 받지 못합니다"):
        assert text in page
    assert private_values(page) == []
    assert call_web(service, "POST", url, b"code=wrong&choice=reject")[0] == 403
    status, page = call_web(service, "POST", url, b"code=test-confirmation&choice=reject")
    assert status == 200 and "거절했습니다" in page
    assert service.status(case_id)["step"] == "rejected" and lnd.writes == []
    assert call_web(service, "POST", url, b"code=test-confirmation")[0] == 403


def test_request_help_is_a_draft_until_the_owner_shares(tmp_path, monkeypatch):
    import nrk.executor as module

    issued = []
    monkeypatch.setattr(module, "issue_grant", lambda lnd, target, seconds: issued.append(seconds) or 9)
    service = executor(tmp_path)
    with pytest.raises(Refused):
        service.agent({"op": "request_help", "amount_sat": 0, "minutes": 5})
    draft = service.agent({"op": "request_help", "amount_sat": 1000, "minutes": 5})
    assert draft["step"] == "awaiting_share_approval" and issued == []
    assert service.overview()[0]["cost_sat"] == 1000
    shared = service.decide(draft["case_id"], True)
    assert set(shared) == {"case_id", "token"} and issued == [300]
    status = service.agent({"op": "status", "case_id": draft["case_id"]})
    assert status["step"] == "sharing" and shared["token"] not in json.dumps(status)


def test_operator_socket_ops(tmp_path):
    service = executor(tmp_path)
    case_id = propose(service)["case_id"]
    assert [row["id"] for row in service.operator({"op": "pending"})] == [case_id]
    row = service.operator({"op": "pending"})[0]
    assert row["by"] == "agent" and row["cost_sat"] == 0 and row["undo"]
    assert service.operator({"op": "decide", "case_id": case_id, "approve": True})["step"] == "resolved"
    with pytest.raises(ValueError):
        service.operator({"op": "decide", "case_id": case_id, "approve": "yes"})


def ask(path, request):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(path))
        client.sendall(json.dumps(request).encode() + b"\n")
        with client.makefile("rb") as stream:
            return json.loads(stream.readline())


def test_agent_socket_refuses_other_uid(tmp_path):
    core = FakeCore()
    service = executor(tmp_path, core=core)
    path = tmp_path / "agent.sock"
    request = {"op": "propose", "template": "enable_core_network", "rationale": "이유"}
    with AgentServer(service, path, os.getuid() + 1):
        assert ask(path, request) == {"오류": FAILURE}
    assert service.records == {} and not path.exists()
    with AgentServer(service, path, os.getuid()):
        assert ask(path, request)["step"] == "awaiting_approval"
        assert ask(path, {**request, "params": {}})["오류"].startswith("에이전트 제안에는")
        assert ask(path, {"op": "status", "case_id": "x" * 5000}) == {"오류": FAILURE}
    assert core.enabled == 0


def test_agent_socket_has_an_overall_deadline_and_a_connection_cap(tmp_path, monkeypatch):
    import nrk.executor as module

    monkeypatch.setattr(module, "BODY_TIMEOUT", 0.5)
    monkeypatch.setattr(module, "AGENT_CONNECTIONS", 2, raising=False)
    service = executor(tmp_path)
    path = tmp_path / "agent.sock"
    with AgentServer(service, path, os.getuid()):
        with socket.socket(socket.AF_UNIX) as client:  # drips one byte at a time
            client.connect(str(path))
            client.settimeout(0.1)
            started, reply = time.monotonic(), b""
            while not reply and time.monotonic() - started < 3:
                try:
                    client.sendall(b" ")
                    reply = client.recv(4096)
                except TimeoutError:
                    pass
            assert json.loads(reply) == {"오류": FAILURE}
            assert time.monotonic() - started < 2
        idle = [socket.socket(socket.AF_UNIX) for _ in range(2)]
        for client in idle:
            client.connect(str(path))
        with socket.socket(socket.AF_UNIX) as extra:
            extra.connect(str(path))
            extra.settimeout(0.3)
            assert extra.recv(16) == b""  # over the cap: closed at once
        for client in idle:
            client.close()
        deadline = time.monotonic() + 3
        while True:
            try:
                assert ask(path, {"op": "status", "case_id": "x"}) == {"오류": "사건을 찾을 수 없습니다."}
                break
            except (ValueError, OSError):
                assert time.monotonic() < deadline
                time.sleep(0.05)


def test_helper_settle_acts_only_on_its_own_invoice(tmp_path, monkeypatch):
    import sys

    from nrk import cli, gateway, settlement

    mine, other = "11" * 32, "22" * 32
    calls = []

    class HelperLnd:
        def receiver(self, method, path, body=None):
            calls.append((method, path))
            return {"state": "OPEN"}

    answers = {"terms": {"payment_hash": mine, "sats": 1000}, "invoice": {"접수": True},
               # The gateway names another pending invoice of the helper's node.
               "settlement": {"payment_hash": other, "state": "cancelled"}}
    monkeypatch.setattr(gateway, "helper_request", lambda url, token, action, body=None: answers[action])
    monkeypatch.setattr(settlement, "helper_node", lambda path: HelperLnd())
    monkeypatch.setattr(settlement, "helper_invoice", lambda lnd, terms: "lnbcrt1")
    token = tmp_path / "case.token"
    token.write_text("t" * 43)

    def run(action):
        monkeypatch.setattr(sys, "argv", ["nrk", "helper", "http://127.0.0.1:1", str(token), action,
                                          "--node", str(tmp_path / "node.json")])
        return cli.main()

    assert run("invoice") == 0
    assert run("settle") == 1 and calls == []  # no invoice on the helper's node touched
    answers["settlement"] = {"payment_hash": mine, "state": "cancelled"}
    assert run("settle") == 0 and ("POST", "/v2/invoices/cancel") in calls


def test_mcp_tools_need_the_agent_socket(tmp_path, monkeypatch):
    settings = tmp_path / "agent.json"
    settings.write_text("{}")
    monkeypatch.setenv("NRK_CONFIG", str(settings))
    for result in (mcp_tools.request_repair("enable_core_network", "이유"),
                   mcp_tools.repair_status("x"), mcp_tools.request_help(1000, 5)):
        assert result == {"오류": mcp_tools.NOT_CONNECTED}
    core = FakeCore()
    service = executor(tmp_path, core=core)
    path = tmp_path / "agent.sock"
    settings.write_text(json.dumps({"agent_socket": str(path)}))
    with AgentServer(service, path, os.getuid()):
        proposed = mcp_tools.request_repair("enable_core_network", "새 블록을 받지 못합니다.")
        assert proposed["step"] == "awaiting_approval"
        assert mcp_tools.repair_status(proposed["case_id"])["step"] == "awaiting_approval"
        service.decide(proposed["case_id"], True)
        assert mcp_tools.repair_status(proposed["case_id"])["step"] == "resolved"
    assert core.enabled == 1


@pytest.mark.e2e
def test_agent_route_restores_core_network_on_regtest(tmp_path, monkeypatch):
    import threading

    from nrk.demo.lab import eventually, lab

    with lab(demo=True) as values:
        (root, _btc, _shop, _customer, _cli, address, core, _payer, _move, _other,
         fall_behind, connect, synced, lag, *_supplier) = values
        service = Executor(root, _shop, core, {"registered_peer": address})
        fall_behind()
        assert core.read("getnetworkinfo")["networkactive"] is False and lag() > 0
        path = root / "agent.sock"
        settings = tmp_path / "agent.json"
        settings.write_text(json.dumps({"agent_socket": str(path)}))
        monkeypatch.setenv("NRK_CONFIG", str(settings))
        with AgentServer(service, path, os.getuid()):
            proposed = mcp_tools.request_repair("enable_core_network", "네트워크가 꺼져 새 블록을 받지 못합니다.")
            case_id = proposed["case_id"]
            assert mcp_tools.repair_status(case_id)["step"] == "awaiting_approval"
            assert mcp_tools.request_repair("enable_core_network", "다시")["오류"]
            assert core.read("getnetworkinfo")["networkactive"] is False  # nothing before approval

            # The lab's Core runs with connect=0 and reached its block supplier by a
            # one-try addnode, so the supplier link is re-offered once the network is
            # back, as a real node's address book would. The executor does not do it.
            def supplier_returns():
                eventually(lambda: core.read("getnetworkinfo")["networkactive"], 15)
                connect()

            environment = threading.Thread(target=supplier_returns, daemon=True)
            environment.start()
            service.decide(case_id, True)
            environment.join(20)
            status = mcp_tools.repair_status(case_id)
            assert service.decide(case_id, True)["step"] == "resolved"
        assert status["step"] == "resolved", status
        rows = {row["label"]: row for row in status["verification"]["checks"]}
        assert rows["네트워크"]["before"] == "꺼짐" and rows["네트워크"]["after"] == "켜짐"
        assert rows["연결된 피어 수"]["before"] == "0" and int(rows["연결된 피어 수"]["after"]) >= 1
        assert status["verification"]["pass"] is True and status["verification"]["checked_at"]
        network = core.read("getnetworkinfo")
        assert network["networkactive"] is True and network["connections"] >= 1
        eventually(synced, 15)
        assert service.records[case_id]["executions"] == 1
        assert (root / "audit.jsonl").read_text().count('"result": "executed"') == 1
        assert private_values(json.dumps(status, ensure_ascii=False)) == []
        assert address not in json.dumps(status) and address.split("@")[0] not in json.dumps(status)


@pytest.mark.e2e
def test_helper_updates_peer_address_through_gateway_on_regtest():
    import threading
    from http.server import ThreadingHTTPServer

    from nrk.demo.lab import lab
    from nrk.gateway import helper_request

    with lab(demo=True) as values:
        root, _btc, shop, _customer, _cli, address, core, _payer, move, other_host = values[:10]
        key = address.split("@")[0]
        service = Executor(root, shop, core, {"registered_peer": address})
        new = move()

        def channel_active():
            return next(row for row in shop.read("ListChannels")["channels"]
                        if row["remote_pubkey"] == key)["active"]

        assert not channel_active()
        grant = service.open_case(300)
        gateway = ThreadingHTTPServer(("127.0.0.1", 0), Web)
        gateway.service, gateway.is_approval = service, False
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{gateway.server_port}"

            def offer(host):
                return helper_request(url, grant["token"], "propose", {
                    "case_id": grant["case_id"], "template": "update_peer_address",
                    "params": {"address": host}, "rationale": "상대 노드 공지의 새 주소입니다."})

            assert offer(other_host) == {"접수": True}
            service.verify_seconds = 4
            wrong = service.decide(grant["case_id"], True)
            assert wrong["step"] == "unresolved" and wrong["verification"]["pass"] is False
            assert wrong["verification"]["checks"][-1]["after"] == "기존 주소 유지"
            assert service.data["registered_peer"] == address and not channel_active()

            assert offer(new) == {"접수": True}
            service.verify_seconds = 10
            right = service.decide(grant["case_id"], True)
            assert right["step"] == "resolved", right
            assert service.data["registered_peer"] == f"{key}@{new}"
            assert channel_active()
            assert list(root.glob("channel-*.backup"))
            shown = json.dumps([wrong, right], ensure_ascii=False)
            assert key not in shown and new not in shown and grant["token"] not in shown
        finally:
            gateway.shutdown()
            thread.join()
            gateway.server_close()
        service.revoke(grant["case_id"])
        assert service.status(grant["case_id"])["access_closed"] is True


def test_paid_case_needs_invoice_and_ending_cancels_and_closes_access(tmp_path, monkeypatch):
    import nrk.executor as module

    monkeypatch.setattr(module, "issue_grant", lambda lnd, target, seconds: 9)
    lnd = FakeLnd(connected=False, active=False)
    service = executor(tmp_path, lnd)
    with pytest.raises(ValueError):
        service.operator({"op": "open", "seconds": 300, "verify_seconds": 5})
    opened = service.operator({"op": "open", "seconds": 300, "sats": 500, "verify_seconds": 5})
    case_id, token = opened["case_id"], opened["token"]
    terms = service.terms(case_id)
    assert terms["sats"] == 500 and terms["verify_seconds"] == 5 and KEY not in json.dumps(terms)
    case = service.cases[case_id]
    service.propose(case_id, case, {"case_id": case_id, "template": "reconnect_peer",
                                    "params": {"peer": pseudonym(case.key, "node", KEY)},
                                    "rationale": "등록된 상대와 연결이 끊겼습니다."})
    with pytest.raises(Refused, match="인보이스"):
        service.decide(case_id, True)
    code = service.prepare(case_id)["code"]
    with pytest.raises(Refused, match="인보이스"):
        service.confirm(case_id, code)
    with pytest.raises(Refused):
        service.attach(case_id, {"payment_request": "lnbcrt1", "extra": 1})
    assert service.overview()[0]["cost_sat"] == 500 and lnd.writes == []
    result = service.decide(case_id, False)
    assert result["step"] == "rejected" and result["access_closed"] is True
    assert result["payout"] == {"status": "cancelled", "amount_sat": 500}
    assert lnd.writes == [("DELETE", 9)]  # the case macaroon is revoked when the case ends
    with pytest.raises(PermissionError):
        service.authorized(token)  # node reads end with the case
    assert service.receipt(token) == case_id  # /settlement and /result keep answering
    assert service.settlement(case_id) == {"payment_hash": terms["payment_hash"],
                                           "state": "cancelled"}
    assert service.result(case_id)["payout"]["status"] == "cancelled"


# ---------------------------------------------------------------- paid plugin route e2e
#
# Agent asks for help over the real agent socket, the owner shares and decides
# outside the chat, the helper (operator of the channel counterparty) works only
# with the case token and its own node, and the reward is paid over the repaired
# channel itself: work first, then the money is locked, then released after the
# re-check (SPEC P2).

E2E_LOG = __import__("logging").getLogger("nrk.e2e")
SATS = 1000


def _bake(lnd, path, permissions):
    from nrk.demo.lab import command

    command([lnd.lncli, f"--rpcserver={lnd.grpc}", "--network=regtest",
             f"--tlscertpath={lnd.cert}", f"--macaroonpath={lnd.admin_mac}", "bakemacaroon",
             f"--save_to={path}", *(f"{entity}:{action}" for entity, action in sorted(permissions))])
    path.chmod(0o600)
    return path


def _nrk(*args, background=False):
    import subprocess
    import sys

    command = [str(Path(sys.executable).parent / "nrk"), *map(str, args)]
    if background:
        return subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    done = subprocess.run(command, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.fixture(scope="module")
def paid_route(tmp_path_factory):
    import threading
    from dataclasses import replace
    from http.server import ThreadingHTTPServer

    from nrk.demo.lab import lab
    from nrk.executor import EXECUTOR_PERMISSIONS
    from nrk.permissions import RECEIVER_PERMISSIONS, macaroon_permissions

    with lab(demo=True) as values:
        root, _btc, shop, customer, cli_shop, address, core, _payer, move, other_host = values[:10]
        state = root / "executor"
        state.mkdir(mode=0o700)
        # Owner: the executor's own least-privilege macaroon, never the LND admin one.
        owner = replace(shop, admin_mac=_bake(shop, state / "executor.macaroon", EXECUTOR_PERMISSIONS))
        assert set(macaroon_permissions(owner.admin_mac.read_bytes())) == EXECUTOR_PERMISSIONS
        # Helper: its own node, hold-invoice calls only, plus GetInfo for the regtest guard.
        helper = root / "helper"
        helper.mkdir(mode=0o700)
        node = helper / "helper-node.json"
        node.write_text(json.dumps({
            "url": customer.url, "cert": str(customer.cert),
            "macaroon": str(_bake(customer, helper / "invoice.macaroon", RECEIVER_PERMISSIONS)),
            "info_macaroon": str(_bake(customer, helper / "info.macaroon",
                                       {("uri", "/lnrpc.Lightning/GetInfo")}))}))
        service = Executor(state, owner, core, {"registered_peer": address})
        new = move()  # the counterparty moved; the registered address no longer answers
        gateway = ThreadingHTTPServer(("127.0.0.1", 0), Web)
        gateway.service, gateway.is_approval = service, False
        thread = threading.Thread(target=gateway.serve_forever, daemon=True)
        thread.start()
        socket_path = root / "agent.sock"
        settings = tmp_path_factory.mktemp("agent") / "agent.json"
        settings.write_text(json.dumps({"agent_socket": str(socket_path)}))
        try:
            with AgentServer(service, socket_path, os.getuid()):
                yield SimpleNamespace(
                    service=service, owner=owner, customer=customer, cli_shop=cli_shop, core=core,
                    address=address, key=address.split("@")[0], new=new, wrong=other_host,
                    node=node, helper=helper, settings=settings, state=state,
                    url=f"http://127.0.0.1:{gateway.server_port}",
                    shop_key=shop.read("GetInfo")["identity_pubkey"])
        finally:
            gateway.shutdown()
            thread.join()
            gateway.server_close()


def _channel(lnd, key):
    return next(row for row in lnd.read("ListChannels")["channels"] if row["remote_pubkey"] == key)


def _payments(route, digest):
    raw = json.loads(route.cli_shop("listpayments", "--include_incomplete"))["payments"]
    return [payment for payment in raw if payment["payment_hash"] == digest]


def _help_case(route, monkeypatch, host):
    """Agent drafts, owner shares, helper reads terms, proposes, attaches its invoice."""
    monkeypatch.setenv("NRK_CONFIG", str(route.settings))
    draft = mcp_tools.request_help(SATS, 5)
    case_id = draft["case_id"]
    assert draft["step"] == "awaiting_share_approval"
    assert mcp_tools.repair_status(case_id)["step"] == "awaiting_share_approval"
    shared = route.service.decide(case_id, True)  # owner, outside the chat
    token = route.helper / f"{case_id}.token"
    token.write_text(shared["token"])
    token.chmod(0o600)
    seen = mcp_tools.repair_status(case_id)
    assert seen["step"] == "sharing" and shared["token"] not in json.dumps(seen)
    terms = _nrk("helper", route.url, token, "terms")
    assert terms["sats"] == SATS and set(terms) == {
        "sats", "payment_hash", "criterion", "verify_seconds", "expires_at"}
    E2E_LOG.info("helper terms: sats=%s verify_seconds=%s criterion=%s", terms["sats"],
                 terms["verify_seconds"], terms["criterion"])
    proposal = route.helper / f"{case_id}.proposal.json"
    proposal.write_text(json.dumps({
        "case_id": case_id, "template": "update_peer_address", "params": {"address": host},
        "rationale": "상대 노드가 공지한 새 주소입니다. 공개키는 그대로입니다."}))
    assert _nrk("helper", route.url, token, "propose", "--proposal", proposal) == {"접수": True}
    assert mcp_tools.repair_status(case_id)["step"] == "proposed"
    with pytest.raises(Refused, match="인보이스"):
        route.service.decide(case_id, True)  # paid case: no invoice, no approval
    attached = _nrk("helper", route.url, token, "invoice", "--node", route.node)
    assert attached["접수"] is True and attached["payment_hash"] == terms["payment_hash"]
    E2E_LOG.info("helper invoice on its own node attached: %s", {k: attached[k] for k in ("접수", "sats")})
    return case_id, token, terms["payment_hash"]


def _decide_while_helper_settles(route, case_id, token):
    settle = _nrk("helper", route.url, token, "settle", "--node", route.node, "--wait", "90",
                  background=True)
    try:
        decided = route.service.decide(case_id, True)
        out, err = settle.communicate(timeout=120)
    finally:
        if settle.poll() is None:
            settle.kill()
            settle.wait()
    assert settle.returncode == 0, err
    return decided, json.loads(out)


@pytest.mark.e2e
def test_paid_help_wrong_address_moves_no_money_on_regtest(paid_route, monkeypatch):
    from nrk.payment import _state
    from nrk.rpc import RPCError

    route = paid_route
    funds = _state(route.owner)[3]
    helper_local = int(_channel(route.customer, route.shop_key)["local_balance"])
    case_id, token, digest = _help_case(route, monkeypatch, route.wrong)
    decided, settled = _decide_while_helper_settles(route, case_id, token)
    E2E_LOG.info("wrong address: step=%s payout=%s helper=%s", decided["step"], decided["payout"], settled)
    assert decided["step"] == "unresolved" and decided["verification"]["pass"] is False
    assert decided["verification"]["checks"][-1]["after"] == "기존 주소 유지"
    assert decided["payout"] == {"status": "cancelled", "amount_sat": SATS}
    assert settled == {"정산": "cancelled", "인보이스": "CANCELED"}
    # Zero sat moved: no payment was ever sent and both sides kept their balances.
    assert _payments(route, digest) == []
    assert _state(route.owner)[3] == funds
    assert int(_channel(route.customer, route.shop_key)["local_balance"]) == helper_local
    assert route.service.data["registered_peer"] == route.address
    assert not _channel(route.owner, route.key)["active"]
    assert decided["access_closed"] is True
    with pytest.raises(RPCError):
        replace_mac(route.owner, route.state / f"{case_id}.macaroon").read("GetInfo", helper=True)
    result = _nrk("helper", route.url, token, "result")
    assert result["step"] == "unresolved" and result["payout"]["status"] == "cancelled"
    E2E_LOG.info("wrong address result for helper: step=%s payout=%s access_closed=%s",
                 result["step"], result["payout"], result["access_closed"])


def replace_mac(lnd, path):
    from dataclasses import replace

    return replace(lnd, read_mac=path, admin_mac=None)


@pytest.mark.e2e
def test_paid_help_repairs_then_pays_over_the_same_channel_on_regtest(paid_route, monkeypatch):
    from nrk.payment import _state
    from nrk.rpc import RPCError

    route = paid_route
    funds = _state(route.owner)[3]
    assert not _channel(route.owner, route.key)["active"]
    case_id, token, digest = _help_case(route, monkeypatch, route.new)
    decided, settled = _decide_while_helper_settles(route, case_id, token)
    E2E_LOG.info("right address: step=%s payout=%s helper=%s", decided["step"], decided["payout"], settled)
    assert decided["step"] == "paid", decided
    assert decided["payout"] == {"status": "paid", "amount_sat": SATS}
    assert decided["verification"]["pass"] is True
    rows = {row["label"]: row for row in decided["verification"]["checks"]}
    assert rows["상대 연결"]["after"] == "연결됨" and rows["등록 주소"]["after"] == "새 주소로 갱신"
    assert settled == {"정산": "released", "인보이스": "SETTLED"}
    # Channel active again on both nodes; the new address is registered, key unchanged.
    assert _channel(route.owner, route.key)["active"]
    assert _channel(route.customer, route.shop_key)["active"]
    assert route.service.data["registered_peer"] == f"{route.key}@{route.new}"
    # Exactly one payment, exact amount, zero fee, over the repaired channel.
    [payment] = _payments(route, digest)
    assert payment["status"] == "SUCCEEDED" and len(payment["htlcs"]) == 1
    assert int(payment["value_sat"]) == SATS and int(payment["fee_sat"]) == 0
    deadline = time.monotonic() + 20
    while _state(route.owner)[3] != funds - SATS:
        assert time.monotonic() < deadline, "owner funds did not settle at baseline - sats"
        time.sleep(0.25)
    # Access ended: case macaroon revoked in LND; /result still answers the same token.
    assert decided["access_closed"] is True
    with pytest.raises(RPCError) as refused:
        replace_mac(route.owner, route.state / f"{case_id}.macaroon").read("GetInfo", helper=True)
    assert refused.value.status is not None
    result = _nrk("helper", route.url, token, "result")
    assert result["step"] == "paid" and result["payout"] == {"status": "paid", "amount_sat": SATS}
    assert result["access_closed"] is True and result["verification"]["pass"] is True
    status = mcp_tools.repair_status(case_id)
    assert status["step"] == "paid" and token.read_text() not in json.dumps(status)
    log = (route.state / "audit.jsonl").read_text().splitlines()
    mine = [json.loads(line) for line in log if case_id in line]
    assert sum(row["result"] == "executed" for row in mine) == 1
    assert [row["operation"] for row in mine if row["surface"] == "settlement"] == ["send", "release"]
    E2E_LOG.info("helper result: step=%s payout=%s access_closed=%s checks=%s", result["step"],
                 result["payout"], result["access_closed"],
                 [(row["label"], row["before"], row["after"], row["pass"])
                  for row in result["verification"]["checks"]])
    E2E_LOG.info("owner payment: status=%s value_sat=%s fee_sat=%s htlcs=%s", payment["status"],
                 payment["value_sat"], payment["fee_sat"], len(payment["htlcs"]))
