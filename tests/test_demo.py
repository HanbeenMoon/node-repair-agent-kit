import time

import pytest
from starlette.testclient import TestClient

from nrk.demo import create_app

pytestmark = pytest.mark.e2e


@pytest.fixture
def console():
    app = create_app(public_url="https://phone.example")
    with TestClient(app, base_url="http://127.0.0.1:8780") as client:
        assert client.get(app.state.login_path, follow_redirects=False).status_code == 303
        assert client.get(app.state.login_path).status_code == 404
        yield client, app.state.demo


def post(client, path, **data):
    response = client.post("/api/"+path, json=data)
    assert response.status_code == 200, response.text
    return response.json()


def invite(client):
    post(client, "lab/break", fault="peer_moved")
    payment = post(client, "store/pay", amount_sat=3000)["store"]["last_payment"]
    assert payment["status"] == "failed" and "비활성" in payment["reason"]
    post(client, "case/diagnose", engine="rules")
    c = post(client, "case/request-help", minutes=5, amount_sat=1000)["case"]
    url = c["helper"]["url"]
    assert url.startswith("https://phone.example/h/")
    token = url.split("/")[-1]
    path = "h/"+token+"/"
    post(client, path+"join", name="손님")
    return path


def propose(client, path, host):
    post(client, path+"propose", template="update_peer_address",
         params={"address": host}, reason="상대 노드 공지")


def test_inactive_then_paid(console, monkeypatch):
    client, demo = console
    path = invite(client)
    deadline = time.monotonic()+60
    while time.monotonic() < deadline:
        assert not demo.channel()["active"]
        time.sleep(1)
    assert not demo.channel()["active"]
    for kind in ("send_coins", "close_channel", "read_invoices"):
        result = post(client, path+"steal", kind=kind)
        assert result["source"] == "lnd" and "permission denied" in result["message"].lower()
    assert "identity_pubkey" not in post(client, path+"read", name="GetInfo")
    propose(client, path, demo.new)
    assert not list(demo.root.glob("channel-*.backup"))
    original = demo.repair_peer

    def observe():
        assert demo.customer.owner("GET", demo.invoice)["state"] == "ACCEPTED"
        return original()

    monkeypatch.setattr(demo, "repair_peer", observe)
    state = post(client, "case/approve")
    assert state["case"]["step"] == "paid"
    assert state["case"]["verification"]["pass"]
    assert state["store"]["last_payment"]["amount_sat"] == 3000
    assert demo.customer.owner("GET", demo.invoice)["state"] == "SETTLED"
    assert list(demo.root.glob("channel-*.backup"))
    assert demo.executor.data["registered_peer"] == demo.key+"@"+demo.new


def test_wrong_key_cancels(console):
    client, demo = console
    path = invite(client)
    assert demo.payer.read("GetInfo")["identity_pubkey"] != demo.key
    propose(client, path, demo.other_host)
    c = post(client, "case/approve")["case"]
    assert c["step"] == "failed" and c["payout"]["status"] == "cancelled"
    assert not c["verification"]["pass"]
    assert demo.customer.owner("GET", demo.invoice)["state"] == "CANCELED"
    assert demo.executor.data["registered_peer"] == demo.address
    assert not demo.channel()["active"]


def test_scope_and_expiry(console):
    client, demo = console
    path = invite(client)
    token = path.split("/")[1]
    public = {"host": "phone.example"}
    assert client.get("/api/state", headers=public).status_code == 404
    assert client.get("/api/"+path+"case", headers=public).status_code == 200
    assert client.post("/api/"+path+"propose", json=dict(template="send_coins",
                       params={}, reason="")).status_code == 400
    client.cookies.clear()
    assert client.post("/api/case/approve", headers={"Authorization": "Bearer "+token}).status_code == 403
    demo.executor.clock = lambda: time.monotonic()+301
    # Amendment 3: after the case ends the helper still reads the final result, nothing else.
    final = client.get("/api/"+path+"case")
    assert final.status_code == 200 and final.json()["result"]["step"] == "expired"
    assert client.post("/api/"+path+"read", json={"name": "GetInfo"}).status_code == 403
    assert client.get("/h/"+token).status_code == 200  # readable "expired" page, no case data
    assert demo.case["step"] == "expired"


def test_core_real_lag_and_recovery(console, monkeypatch):
    client, demo = console
    before = post(client, "lab/break", fault="core_network_off")["node"]["core"]
    assert not before["network_active"] and not demo.synced()
    from nrk import engines
    diagnose = engines.diagnose

    def measured(card, engine, timeout):
        assert set(card) == {"observations"}
        assert card["observations"]["core_blocks_behind"] == 3
        return diagnose(card, engine, timeout)

    monkeypatch.setattr(engines, "diagnose", measured)
    assert demo.case["route"] is None
    demo.case["fault"] = "peer_moved"  # mislabel the injection: observations must still win
    assert post(client, "case/diagnose", engine="rules")["case"]["route"] == "ai"
    state = post(client, "case/approve")
    assert state["case"]["step"] == "resolved" and demo.synced()
    assert state["node"]["core"]["blocks"] > before["blocks"]


def test_revoke(console):
    client, demo = console
    path = invite(client)
    scoped = demo.executor.active(demo.grant["case_id"]).lnd
    assert scoped.read("GetInfo", helper=True)
    post(client, "case/revoke")
    # Amendment 3: the result stays readable after revoke; every helper POST is refused.
    final = client.get("/api/"+path+"case")
    assert final.status_code == 200 and final.json()["result"]["step"] == "rejected"
    assert client.post("/api/"+path+"steal", json={"kind": "send_coins"}).status_code == 403
    with pytest.raises(RuntimeError):
        scoped.read("GetInfo", helper=True)
