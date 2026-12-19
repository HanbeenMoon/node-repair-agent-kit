"""The plugin route on the demo's disposable nodes: an AI tool asks, the owner page decides."""
import json

import pytest
from starlette.testclient import TestClient

from nrk import server as mcp
from nrk.demo import create_app

pytestmark = pytest.mark.e2e


@pytest.fixture
def console(tmp_path, monkeypatch):
    config = tmp_path / "plugin" / "agent.json"
    app = create_app(public_url="https://phone.example", plugin_config=config)
    with TestClient(app, base_url="http://127.0.0.1:8780") as client:
        assert client.get(app.state.login_path, follow_redirects=False).status_code == 303
        monkeypatch.setenv("NRK_CONFIG", str(config))
        yield client, app.state.demo


def post(client, path, **data):
    response = client.post("/api/"+path, json=data)
    assert response.status_code == 200, response.text
    return response.json()


def writes(state, call):
    return [row for row in state["live"]["log"] if row["kind"] == "write" and row["call"] == call]


def test_plugin_repairs_core_network_after_owner_page_approval(console):
    client, demo = console
    assert post(client, "lab/break", fault="core_network_off")["case"]["step"] == "detected"
    assert json.loads(demo.plugin.config.read_text())["agent_socket"].endswith("agent.sock")
    assert demo.plugin.config.stat().st_mode & 0o077 == 0

    # The AI tool reads with the read-only config and can only ask.
    assert "core.network_disabled" in mcp.node_health()["장애"]
    assert mcp.repair_playbooks()["core_sync"]["repair"] == "enable_core_network"
    asked = mcp.request_repair("enable_core_network", "네트워크가 꺼져 새 블록을 받지 못합니다.")
    assert asked["step"] == "awaiting_approval", asked
    assert "오류" in mcp.request_repair("sendcoins", "돈 보내기")

    state = client.get("/api/state").json()
    card, = state["plugin"]["cases"]
    assert card["id"] == asked["case_id"] and card["by"] == "agent" and card["cost_sat"] == 0
    assert state["plugin"]["config_path"] == str(demo.plugin.config)
    assert state["live"]["core"]["network_active"] is False       # nothing ran before the decision
    assert not writes(state, "setnetworkactive true")

    # Only the owner page decides: not the helper host, not a request without the owner cookie.
    body = dict(case_id=card["id"], approve=True)
    assert client.post("/api/plugin/decide", json=body, headers={"host": "phone.example"}).status_code == 404
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert client.post("/api/plugin/decide", json=body).status_code == 403
    client.cookies.update(cookies)
    assert client.get("/api/state").json()["live"]["core"]["network_active"] is False

    state = post(client, "plugin/decide", **body)
    core = state["live"]["core"]
    assert core["network_active"] is True and core["peers"] >= 1 and core["behind"] == 0
    assert state["plugin"]["cases"][0]["step"] == "resolved"
    assert state["plugin"]["cases"][0]["verification"]["pass"] is True
    assert len(writes(state, "setnetworkactive true")) == 1
    # The page's own case closes with the plugin's repair and real before/after values.
    case = state["case"]
    assert case["step"] == "resolved" and case["proposal"]["by"] == "plugin"
    assert case["before"]["core"]["network_active"] is False
    assert case["after"]["core"]["network_active"] is True
    assert case["verification"]["checks"][-1]["pass"] is True

    seen = mcp.repair_status(asked["case_id"])
    assert seen["step"] == "resolved" and seen["verification"]["pass"] is True
    assert "127.0.0.1" not in json.dumps(seen)

    # A second decision cannot run it again.
    again = post(client, "plugin/decide", **body)
    assert len(writes(again, "setnetworkactive true")) == 1


def test_plugin_rejection_changes_nothing_and_help_stays_on_the_page(console):
    client, demo = console
    post(client, "lab/break", fault="core_network_off")
    asked = mcp.request_repair("enable_core_network", "네트워크가 꺼져 있습니다.")
    state = post(client, "plugin/decide", case_id=asked["case_id"], approve=False)
    assert state["plugin"]["cases"][0]["step"] == "rejected"
    assert state["live"]["core"]["network_active"] is False
    assert state["case"]["step"] == "detected"
    assert not writes(state, "setnetworkactive true")
    assert mcp.repair_status(asked["case_id"])["step"] == "rejected"

    draft = mcp.request_help(1000, 5)
    assert draft["step"] == "awaiting_share_approval", draft
    response = client.post("/api/plugin/decide", json=dict(case_id=draft["case_id"], approve=True))
    assert response.status_code == 409
    assert demo.executor.cases == {}                                # no invite was created
    post(client, "plugin/decide", case_id=draft["case_id"], approve=False)
    assert mcp.repair_status(draft["case_id"])["step"] == "rejected"
