"""Amendment 3: the page shows the real node next to every step."""
import base64
import json
import time

import pytest
from starlette.testclient import TestClient

from nrk.demo import create_app
from nrk.permissions import HELPER_READS

pytestmark = pytest.mark.e2e


@pytest.fixture
def console():
    app = create_app(public_url="https://phone.example")
    with TestClient(app, base_url="http://127.0.0.1:8780") as client:
        assert client.get(app.state.login_path, follow_redirects=False).status_code == 303
        yield client, app.state.demo


def post(client, path, **data):
    response = client.post("/api/"+path, json=data)
    assert response.status_code == 200, response.text
    return response.json()


def get(client, path="state"):
    response = client.get("/api/"+path)
    assert response.status_code == 200, response.text
    return response.json()


def writes(log):
    return [(row["node"], row["call"], row["result"]) for row in log if row["kind"] == "write"]


def until(read, check, seconds):
    deadline = time.monotonic() + seconds
    while True:
        value = read()
        if check(value):
            return value
        assert time.monotonic() < deadline, value
        time.sleep(0.2)


def test_core_route_live_values_and_refresh(console):
    client, demo = console
    state = get(client)
    base = state["baseline"]
    assert "log" not in base and base["core"]["network_active"] is True and base["core"]["behind"] == 0
    assert base["core"]["peers"] >= 1 and "…" in base["core"]["best_hash"]
    assert base["lnd"]["version"].startswith("0.") and base["lnd"]["synced"] is True

    broken = post(client, "lab/break", fault="core_network_off")
    live, before = broken["live"], broken["case"]["before"]
    assert live["core"]["network_active"] is False and live["core"]["peers"] == 0
    assert live["core"]["behind"] >= 3 and live["core"]["supplier_blocks"] > live["core"]["blocks"]
    assert "log" not in before and before["core"]["network_active"] is False
    assert broken["case"]["after"] is None
    assert broken["case"]["timeline"][0]["live"]["network_active"] is False
    assert broken["case"]["timeline"][0]["live"]["peers"] == 0

    # No request at all: the periodic task alone must see the supplier's new block.
    start = json.loads(demo.snapshot)["live"]
    demo.supplier.mine(1)
    seen = until(lambda: json.loads(demo.snapshot)["live"],
                 lambda now: now["core"]["supplier_blocks"] == start["core"]["supplier_blocks"] + 1, 3)
    assert seen["read_at"] > start["read_at"]
    assert seen["core"]["behind"] == start["core"]["behind"] + 1
    assert get(client)["live"]["core"]["behind"] == seen["core"]["behind"]

    post(client, "case/diagnose", engine="rules")
    done = post(client, "case/approve")
    live, after = done["live"], done["case"]["after"]
    assert done["case"]["step"] == "resolved"
    assert live["core"]["network_active"] is True and live["core"]["peers"] >= 1
    assert live["core"]["behind"] == 0 and live["core"]["blocks"] > before["core"]["blocks"]
    assert after["core"]["network_active"] is True and after["core"]["blocks"] > before["core"]["blocks"]
    assert after["core"]["best_hash"] != before["core"]["best_hash"]
    assert done["case"]["timeline"][-1]["live"]["network_active"] is True
    assert [call for _, call, _ in writes(live["log"])] == [
        "setnetworkactive false", "setnetworkactive true", "addnode onetry"]
    assert ("core", "setnetworkactive true", "networkactive=true") in writes(live["log"])
    network = [row["result"] for row in live["log"]
               if row["kind"] == "read" and row["call"] == "getnetworkinfo"]
    assert network[0].startswith("networkactive=true") and "networkactive=false · connections=0" in network
    assert network[-1].startswith("networkactive=true")
    assert len(live["log"]) <= 40
    assert client.post("/api/case/reopen", json={}).status_code == 409  # resolved is final

    # Rejected while broken: reopen gives a new case. Healed by hand: reopen is refused.
    post(client, "lab/reset")
    post(client, "lab/break", fault="core_network_off")
    post(client, "case/diagnose", engine="rules")
    rejected = post(client, "case/reject")["case"]
    assert rejected["step"] == "rejected" and rejected["after"]["core"]["network_active"] is False
    reopened = post(client, "case/reopen")["case"]
    assert reopened["id"] != rejected["id"] and reopened["step"] == "detected"
    post(client, "case/diagnose", engine="rules")
    post(client, "case/reject")
    demo.core.enable_network()
    demo.connect()
    until(lambda: get(client)["live"]["core"], lambda core: core["behind"] == 0 and core["peers"], 10)
    assert client.post("/api/case/reopen", json={}).status_code == 409
    assert demo.case["step"] == "rejected"


def invite(client, demo):
    post(client, "case/diagnose", engine="rules")
    c = post(client, "case/request-help", minutes=5, amount_sat=1000)["case"]
    path = "h/"+c["helper"]["url"].split("/")[-1]+"/"
    post(client, path+"join", name="상대 운영자")
    return path


def test_human_route_refund_reopen_and_paid(console, monkeypatch):
    client, demo = console
    base = get(client)["baseline"]
    assert base["channel"]["active"] is True and base["channel"]["peer_side_active"] is True
    assert base["lnd"]["peer_connected"] is True and base["reward"]["state"] == "none"
    assert base["access"]["state"] == "none" and base["lnd"]["registered_address"] == demo.old

    post(client, "lab/break", fault="peer_moved")
    assert post(client, "store/pay", amount_sat=3000)["store"]["last_payment"]["status"] == "failed"
    path = invite(client, demo)
    live = get(client)["live"]
    assert live["channel"]["active"] is False and live["channel"]["peer_side_active"] is False
    assert live["lnd"]["peer_connected"] is False
    assert live["access"]["state"] == "active" and live["access"]["reads"] == list(HELPER_READS)
    card = get(client, path+"case")
    assert card["result"] is None and card["access"]["state"] == "active"
    assert card["view"]["synced"] is True and card["view"]["channel_active"] is False
    first = demo.case["id"]

    # Wrong address: LND refuses the key, the held reward is cancelled and reads back CANCELED.
    post(client, path+"propose", template="update_peer_address",
         params={"address": demo.other_host}, reason="다른 노드 주소")
    failed = post(client, "case/approve")
    c = failed["case"]
    assert c["step"] == "failed" and c["payout"]["status"] == "cancelled"
    assert c["payout"]["invoice_state"] == "CANCELED" and c["payout"]["refunded"] is True
    assert demo.customer.owner("GET", demo.invoice)["state"] == "CANCELED"
    assert set(c["failure"]) == {"reason", "money", "next"} and all(c["failure"].values())
    assert failed["live"]["lnd"]["registered_address"] == demo.old
    assert demo.executor.data["registered_peer"] == demo.address
    assert c["helper"]["access_closed"] is True and failed["live"]["access"]["state"] == "revoked"
    assert failed["live"]["reward"]["state"] == "CANCELED"
    calls = [call for _, call, _ in writes(failed["live"]["log"])]
    assert calls[-4:] == ["SendPaymentV2", "ConnectPeer", "CancelInvoice", "DeleteMacaroonID"]
    assert calls[-5] == "AddHoldInvoice"
    assert writes(failed["live"]["log"])[-4][2] == "FAILED · 1000 sat · 수리비"

    # The helper keeps the final result; every POST is refused.
    final = client.get("/api/"+path+"case")
    assert final.status_code == 200
    final = final.json()
    assert final["result"]["step"] == "failed" and final["result"]["access_closed"] is True
    assert final["result"]["receipt"]["state"] == "CANCELED" and final["access"]["state"] == "closed"
    assert final["view"]["channel_active"] is False and final["options"] == []
    for action, body in (("join", {"name": "x"}), ("read", {"name": "GetInfo"}),
                         ("steal", {"kind": "send_coins"}),
                         ("propose", {"template": "update_peer_address",
                                      "params": {"address": demo.new}, "reason": ""})):
        assert client.post("/api/"+path+action, json=body).status_code == 403

    # Reopen on the same broken nodes: new id, old link closed.
    again = post(client, "case/reopen")["case"]
    assert again["id"] != first and again["step"] == "detected" and again["after"] is None
    assert again["before"]["channel"]["active"] is False and again["before"]["access"]["state"] == "none"
    assert client.get("/api/"+path+"case").status_code == 403
    path = invite(client, demo)
    scoped = demo.executor.active(demo.grant["case_id"]).lnd
    case_mac = scoped.read_mac.read_bytes()
    assert scoped.read("GetInfo", helper=True)
    for kind in ("send_coins", "close_channel", "read_invoices"):
        assert post(client, path+"steal", kind=kind)["denied"]
    post(client, path+"propose", template="update_peer_address",
         params={"address": demo.new}, reason="상대 노드 공지")
    held = []
    original = demo.repair_peer

    def observe():
        held.append(demo.live()["reward"]["state"])
        return original()

    monkeypatch.setattr(demo, "repair_peer", observe)
    done = post(client, "case/approve")
    c, live = done["case"], done["live"]
    assert c["step"] == "paid" and held == ["ACCEPTED"]
    assert live["channel"]["active"] is True and live["channel"]["peer_side_active"] is True
    assert live["lnd"]["peer_connected"] is True and live["lnd"]["registered_address"] == demo.new
    assert live["reward"]["state"] == "SETTLED" and live["reward"]["amount_sat"] == 1000
    assert c["payout"]["invoice_state"] == "SETTLED" and c["payout"]["refunded"] is False
    assert live["access"]["state"] == "revoked" and c["helper"]["access_closed"] is True
    with pytest.raises(RuntimeError):
        scoped.read("GetInfo", helper=True)  # LND itself refuses the old macaroon
    steps = {row["text"]: row["live"] for row in c["timeline"]}
    assert steps["수리비가 잠겼습니다. 승인한 주소로 연결합니다."]["reward"] == "ACCEPTED"
    assert c["timeline"][-1]["live"]["reward"] == "SETTLED"
    assert c["timeline"][-1]["live"]["channel_active"] is True

    before, after = c["before"], c["after"]
    assert (before["channel"]["active"], after["channel"]["active"]) == (False, True)
    assert (before["channel"]["peer_side_active"], after["channel"]["peer_side_active"]) == (False, True)
    assert (before["lnd"]["peer_connected"], after["lnd"]["peer_connected"]) == (False, True)
    assert (before["lnd"]["registered_address"], after["lnd"]["registered_address"]) == (demo.old, demo.new)
    assert (before["reward"]["state"], after["reward"]["state"]) == ("none", "SETTLED")
    assert (before["access"]["state"], after["access"]["state"]) == ("none", "revoked")

    log = live["log"]
    assert [call for _, call, _ in writes(log)][-7:] == [
        "AddHoldInvoice", "SendPaymentV2", "ConnectPeer", "AddInvoice", "SendPaymentV2",
        "SettleInvoice", "DeleteMacaroonID"]
    assert writes(log)[-6] == ("lnd", "SendPaymentV2", "SUCCEEDED · 1000 sat · 수리비")
    assert writes(log)[-3] == ("peer", "SendPaymentV2", "SUCCEEDED · 3000 sat")
    assert [row["call"] for row in log if row["kind"] == "denied"][-3:] == [
        "SendCoins", "CloseChannel", "ListInvoices"]
    text = json.dumps(log, ensure_ascii=False)
    preimage = base64.b64decode(demo.customer.owner("GET", demo.invoice)["r_preimage"])
    secrets = (case_mac.hex(), demo.shop.admin_mac.read_bytes().hex(),
               demo.customer.admin_mac.read_bytes().hex(), preimage.hex(),
               base64.b64encode(preimage).decode(), path.split("/")[1])
    assert not any(secret in text for secret in secrets)

    final = client.get("/api/"+path+"case").json()
    assert final["result"]["step"] == "paid" and final["result"]["receipt"]["state"] == "SETTLED"
    assert final["result"]["checks"] and all(row["pass"] for row in final["result"]["checks"])
    assert client.post("/api/"+path+"read", json={"name": "GetInfo"}).status_code == 403
