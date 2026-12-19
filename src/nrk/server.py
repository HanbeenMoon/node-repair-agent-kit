"""Read-only MCP surface. Repairs require the separate operator executor."""
import json
import os
import socket
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .playbooks import assess
from .repair import build_card, channel_counts, faults, log_excerpt, propose
from .rpc import config

server = FastMCP("노드 수리 에이전트 키트")
NOT_CONNECTED = "실행기가 연결되지 않았습니다. 운영자가 에이전트 설정에 agent_socket을 추가해야 합니다."
UNREACHABLE = "실행기에 연결하지 못했습니다. 운영자에게 실행기가 켜져 있는지 확인해 달라고 하세요."
MAX_REPLY = 65_536


def ask_executor(request: dict) -> dict:
    """Send one request to the executor's agent socket. The agent never runs anything itself."""
    try:
        path = json.loads(Path(os.environ["NRK_CONFIG"]).read_text())["agent_socket"]
    except (KeyError, OSError, ValueError, TypeError):
        return {"오류": NOT_CONNECTED}
    if not isinstance(path, str) or not path:
        return {"오류": NOT_CONNECTED}
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(15)
            client.connect(path)
            client.sendall(json.dumps(request, ensure_ascii=False).encode() + b"\n")
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(MAX_REPLY))
        return reply if isinstance(reply, dict) else {"오류": UNREACHABLE}
    except (OSError, ValueError):
        return {"오류": UNREACHABLE}


@server.tool()
def node_health() -> dict:
    """로컬 노드의 상태와 개인정보를 제외한 로그를 확인합니다."""
    try:
        data, lnd, core = config(os.environ["NRK_CONFIG"])
        return {"장애": faults(lnd, core), "로그": log_excerpt(data.get("logs", []))}
    except (ValueError, KeyError, OSError, RuntimeError):
        return {"오류": "노드 연결과 읽기 전용 설정을 확인하세요."}


@server.tool()
def lightning_summary() -> dict:
    """로컬 라이트닝 노드의 동기화 여부와 채널 수를 확인합니다."""
    try:
        _, lnd, _ = config(os.environ["NRK_CONFIG"])
        return {"체인 동기화": lnd.read("GetInfo")["synced_to_chain"],
                "채널": channel_counts(lnd.read("ListChannels")["channels"],
                                    lnd.read("PendingChannels"))}
    except (ValueError, KeyError, OSError, RuntimeError):
        return {"오류": "라이트닝 연결과 읽기 전용 설정을 확인하세요."}


@server.tool()
def case_card(fault: str) -> dict:
    """장애에 대한 사건 카드 초안을 만듭니다."""
    try:
        data, lnd, core = config(os.environ["NRK_CONFIG"])
        return build_card(lnd, core, fault, logs=data.get("logs", []))
    except (ValueError, KeyError, OSError, RuntimeError):
        return {"오류": "사건 종류와 노드 상태를 확인하세요."}


@server.tool()
def helper_proposal(card: dict) -> dict:
    """사건 카드에 맞는 제안을 만듭니다."""
    try:
        return propose(card)
    except (ValueError, TypeError):
        return {"오류": "사건 카드의 번호와 내용을 확인하세요."}


@server.tool()
def repair_playbooks() -> dict:
    """동기화, 상대 연결, 채널 대기 상태와 해결 기준을 확인합니다."""
    try:
        data, lnd, core = config(os.environ["NRK_CONFIG"])
        return assess(lnd, core, data.get("core_data_dir"), data.get("self_repair_peer"))
    except (ValueError, KeyError, OSError, RuntimeError):
        return {"오류": "노드 연결과 읽기 전용 설정을 확인하세요."}


@server.tool()
def request_repair(template: str, rationale: str) -> dict:
    """허용된 직접 수리(enable_core_network 또는 reconnect_peer)를 운영자 승인 대기로 요청합니다.
    인자는 받지 않으며 대상은 등록된 상대입니다. 실행은 운영자가 대화창 밖에서 승인해야만 합니다."""
    return ask_executor({"op": "propose", "template": template, "rationale": rationale})


@server.tool()
def repair_status(case_id: str) -> dict:
    """요청한 수리의 단계와 재검사 결과(항목별 전·후, 통과 여부, 확인 시각)를 확인합니다."""
    return ask_executor({"op": "status", "case_id": case_id})


@server.tool()
def request_help(amount_sat: int, minutes: int) -> dict:
    """상대 노드 운영자에게 보낼 도움 요청 초안을 만듭니다. 운영자가 승인하기 전에는 아무것도 공유하지 않습니다."""
    return ask_executor({"op": "request_help", "amount_sat": amount_sat, "minutes": minutes})


def main():
    server.run(transport="stdio")
