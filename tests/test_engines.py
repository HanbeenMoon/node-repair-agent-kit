import asyncio
import json
import os
from pathlib import Path
import subprocess
import time

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from nrk import engines

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "plugin/install.sh"


def fake_cli(tmp_path, monkeypatch, engine, body):
    cmd = tmp_path / engine
    cmd.write_text("#!/usr/bin/env python3\nimport json, os, sys, time\n" + body)
    cmd.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USER", "nrk-test-user")
    for key in ("NRK_CONFIG", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(key, "private-test-value")


CORE_OFF = {"core_network_active": False, "core_peers": 0, "core_blocks_behind": 6}
MOVED = {"core_network_active": True, "core_peers": 1, "core_blocks_behind": 0, "channels_total": 1,
         "channels_active": 0, "channels_pending_open": 0, "channel_peer_connected": False,
         "reconnect_to_registered_address_failed": True, "last_payment_failed": True}


def test_rules():
    assert engines.available()[0]["available"]
    assert engines.diagnose({"observations": CORE_OFF})["can_self_repair"]
    moved = engines.diagnose({"observations": MOVED})
    assert moved["choice"] == "update_peer_address" and not moved["can_self_repair"] and moved["why_human"]
    healthy = {**MOVED, "channels_active": 1, "channel_peer_connected": True}
    for seen in ({}, healthy, {**MOVED, "reconnect_to_registered_address_failed": False},
                 {**MOVED, "channels_pending_open": 1}, {"core_network_active": 0}):
        assert engines.diagnose({"observations": seen})["choice"] == "unknown"


def test_fault_label_is_ignored():
    """The injected fault name must never stand in for a diagnosis."""
    assert engines.diagnose({"fault": "core_network_off"})["choice"] == "unknown"
    assert engines.diagnose({"fault": "peer_moved", "observations": CORE_OFF})["choice"] == "enable_core_network"


@pytest.mark.parametrize("engine", ["claude", "codex", "gemini"])
def test_cli_projection(tmp_path, monkeypatch, engine):
    body = """
s = sys.stdin.read()
assert 'private-test-value' not in os.environ.values() and os.environ.get('USER') == 'nrk-test-user'
assert 'INJECT' not in s and 'peer_moved' not in s and 'channel_peer_connected' in s
args = sys.argv[1:]
if 'claude' in sys.argv[0].split('/')[-1]:
    assert '--strict-mcp-config' in args and args[args.index('--tools')+1] == ''
elif '--sandbox' in args:
    assert '--ignore-user-config' in args and 'read-only' in args
else:
    assert '--allowed-mcp-server-names' in args and 'plan' in args and '--policy' in args
"""
    obj = {"choice": "update_peer_address", "cause": "상대 주소 변경 가능성이 있습니다."}
    output = {"codex": obj, "claude": {"structured_output": obj},
              "gemini": {"response": json.dumps(obj)}}[engine]
    fake_cli(tmp_path, monkeypatch, engine, body + f"print({json.dumps(output)!r})")
    card = {"fault": "peer_moved", "log_excerpt": ["INJECT"], "cookie": "INJECT",
            "observations": {**MOVED, "note": "INJECT", "core_peers": "INJECT"}}
    result = engines.diagnose(card, engine, 2)
    assert result == {**engines.diagnose(card), "engine": engine, "cause": obj["cause"]}


def test_wrong_choice_is_rejected(tmp_path, monkeypatch):
    fake_cli(tmp_path, monkeypatch, "codex",
             "print(json.dumps({'choice':'enable_core_network','cause':'x'}))")
    result = engines.diagnose({"observations": MOVED}, "codex", 2)
    assert result["engine"] == "rules" and result["choice"] == "update_peer_address"
    assert result["rejected_choice"] == "enable_core_network" and not result["can_self_repair"]


@pytest.mark.parametrize("output", ["bad", "null", '{"cause": 2}', '{"choice":"rm","cause":"x"}',
                                    '{"choice":"unknown","cause":"x","can_self_repair":true}'])
def test_malformed_output(tmp_path, monkeypatch, output):
    fake_cli(tmp_path, monkeypatch, "codex", f"print({output!r})")
    result = engines.diagnose({"observations": MOVED}, "codex", 1)
    assert result["fallback_reason"] and result["engine"] == "rules"
    assert not result["can_self_repair"]


def test_deadline_and_exit(tmp_path, monkeypatch):
    fake_cli(tmp_path, monkeypatch, "codex", "time.sleep(20)")
    start = time.monotonic()
    assert engines.diagnose({}, "codex", .15)["fallback_reason"] == "시간 초과"
    assert time.monotonic() - start < 3
    fake_cli(tmp_path, monkeypatch, "codex", "sys.exit(41)")
    assert "41" in engines.diagnose({}, "codex", 1)["fallback_reason"]
    monkeypatch.setenv("PATH", "")
    assert engines.diagnose({}, "codex", 1)["engine"] == "rules"


@pytest.mark.parametrize("tool,relative", [
    ("claude", ".local/share/nrk/claude/.mcp.json"),
    ("codex", ".codex/config.toml"),
    ("gemini", ".gemini/extensions/node-repair-kit/gemini-extension.json"),
    ("cursor", ".cursor/mcp.json"),
])
def test_install(tmp_path, tool, relative):
    def run(action, *extra, ok=True):
        proc = subprocess.run([INSTALL, action, "--for", tool, *extra], capture_output=True,
                              env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})
        assert (proc.returncode == 0) == ok, proc.stderr

    path = tmp_path / relative
    original = {"cursor": b'{"mcpServers":{"old":{"command":"old"}}}',
                "codex": b'# old\n[mcp_servers.old]\ncommand="old"\n'}.get(tool)
    if original:
        path.parent.mkdir(parents=True)
        path.write_bytes(original)
        path.chmod(0o640)
    run("install", "--dry-run")
    assert not (tmp_path / ".local/state").exists()
    run("install")
    installed = path.read_bytes()
    assert b"nrk-mcp" in installed
    if original:
        assert b"old" in installed
    run("install", ok=False)
    path.write_bytes(installed + b" ")
    run("uninstall", ok=False)
    assert path.read_bytes() == installed + b" "
    path.write_bytes(installed)
    run("uninstall")
    if original:
        assert path.read_bytes() == original and path.stat().st_mode & 0o777 == 0o640
    else:
        assert not path.exists()


def test_handshake(tmp_path):
    async def check():
        spec = StdioServerParameters(command="nrk-mcp", env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})
        async with stdio_client(spec) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                names = {tool.name for tool in (await session.list_tools()).tools}
                assert {"node_health", "lightning_summary", "case_card", "repair_playbooks",
                        "helper_proposal"} <= names
                print(sorted(names))
    asyncio.run(asyncio.wait_for(check(), 10))
