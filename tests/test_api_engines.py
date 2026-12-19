"""Bring-your-own-key engines: same prompt, same measured values, same code-side check as the CLIs."""
import json

import httpx
import pytest

from nrk import engines

MOVED = {"core_network_active": True, "core_peers": 1, "core_blocks_behind": 0, "channels_total": 1,
         "channels_active": 0, "channels_pending_open": 0, "channel_peer_connected": False,
         "reconnect_to_registered_address_failed": True, "last_payment_failed": True}
CARD = {"fault": "peer_moved", "log_excerpt": ["INJECT"], "cookie": "INJECT",
        "observations": {**MOVED, "note": "INJECT", "core_peers": "INJECT"}}
KEY = "sk-test-not-a-real-key"
OBJ = {"choice": "update_peer_address", "cause": "상대 노드 주소가 바뀌어 연결되지 않습니다."}


def reply(engine, obj=OBJ, wrap=False):
    text = json.dumps(obj, ensure_ascii=False)
    if wrap:
        text = "```json\n" + text + "\n```"
    if engine == "openai":
        return {"output": [{"type": "reasoning"},
                           {"type": "message", "content": [{"type": "output_text", "text": text}]}]}
    return {"content": [{"type": "text", "text": text}]}


@pytest.fixture
def api(monkeypatch):
    calls = []

    def install(engine, status=200, body=None, error=None):
        for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "NRK_OPENAI_MODEL", "NRK_ANTHROPIC_MODEL"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(engines._API[engine]["key"], KEY)

        def post(url, headers, json, timeout):
            calls.append(dict(url=url, headers=headers, json=json, timeout=timeout))
            if error:
                raise error
            return httpx.Response(status, json=reply(engine) if body is None else body,
                                  request=httpx.Request("POST", url))
        monkeypatch.setattr(engines.httpx, "post", post)
        return calls
    return install


@pytest.mark.parametrize("engine", ["openai", "anthropic"])
def test_api_engine_accepts_supported_choice(api, engine):
    calls = api(engine)
    result = engines.diagnose(CARD, engine, 7)
    assert result == {**engines.diagnose(CARD), "engine": engine, "cause": OBJ["cause"]}
    assert "fallback_reason" not in result
    (call,) = calls
    sent = json.dumps(call["json"], ensure_ascii=False)
    assert "INJECT" not in sent and "peer_moved" not in sent and "cookie" not in sent
    assert "channel_peer_connected" in sent and engines._PROMPT.strip()[:20] in sent
    assert call["timeout"] == 7 and call["url"].startswith("https://")
    assert KEY in json.dumps(call["headers"]) and KEY not in sent
    assert call["json"]["model"] == engines._API[engine]["model"]
    if engine == "openai":
        assert call["json"]["text"]["format"]["schema"] == engines._SCHEMA and call["json"]["store"] is False


def test_anthropic_fenced_json_is_read(api):
    api("anthropic", body=reply("anthropic", wrap=True))
    assert engines.diagnose({"observations": MOVED}, "anthropic", 5)["engine"] == "anthropic"


def test_model_override(api, monkeypatch):
    calls = api("openai")
    monkeypatch.setenv("NRK_OPENAI_MODEL", "gpt-other")
    engines.diagnose({"observations": MOVED}, "openai", 5)
    assert calls[0]["json"]["model"] == "gpt-other"


def test_api_wrong_choice_is_rejected(api):
    api("openai", body=reply("openai", {"choice": "enable_core_network", "cause": "x"}))
    result = engines.diagnose({"observations": MOVED}, "openai", 5)
    assert result["engine"] == "rules" and result["choice"] == "update_peer_address"
    assert result["rejected_choice"] == "enable_core_network" and not result["can_self_repair"]


@pytest.mark.parametrize("status,body,error,reason", [
    (401, {"error": {"message": KEY}}, None, "API 응답 401"),
    (200, {"output": []}, None, "응답 형식 오류"),
    (200, reply("openai", {"choice": "update_peer_address", "cause": "x", "extra": 1}), None, "응답 형식 오류"),
    (200, None, httpx.ReadTimeout("slow"), "시간 초과"),
    (200, None, httpx.ConnectError("down"), "API 연결 실패"),
])
def test_api_failures_fall_back(api, status, body, error, reason):
    api("openai", status, body, error)
    result = engines.diagnose({"observations": MOVED}, "openai", 5)
    assert result["engine"] == "rules" and result["fallback_reason"] == reason
    assert result["choice"] == "update_peer_address" and KEY not in json.dumps(result, ensure_ascii=False)


def test_missing_key(monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  ")
    listed = {e["id"]: e for e in engines.available()}
    assert not listed["openai"]["available"] and not listed["anthropic"]["available"]
    assert "gpt-6-luna" in listed["openai"]["label"]
    result = engines.diagnose({"observations": MOVED}, "openai", 5)
    assert result["engine"] == "rules" and result["fallback_reason"] == "API 키 없음"
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    assert {e["id"]: e for e in engines.available()}["openai"]["available"]
