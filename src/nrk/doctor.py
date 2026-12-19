"""Re-run the U1 install checks. Each check is a function that returns one row."""

import os
import pwd
from pathlib import Path

from .executor import EXECUTOR_PERMISSIONS
from .permissions import assert_read_only, macaroon_permissions
from .rpc import RPCError, TEST_CHAINS, config

NODE_ERRORS = (RPCError, ValueError, OSError, KeyError, TypeError)


def row(check, ok, detail, retry=""):
    return {"check": check, "ok": bool(ok), "detail": detail, "retry": "" if ok else retry}


def line(item):
    text = f"{'통과' if item['ok'] else '실패'} · {item['check']} · {item['detail']}"
    return text if item["ok"] else f"{text} · 다시 시도: {item['retry']}"


def lnd_network(lnd):
    """Returns (row, network or None). Reads GetInfo with the agent's read macaroon."""
    check = "LND 연결과 네트워크"
    try:
        network = lnd.network()
    except NODE_ERRORS:
        return row(check, False, "조회 권한으로 LND GetInfo를 읽지 못했습니다.",
                   "LND REST 주소, TLS 인증서, 조회 매커룬 경로와 LND 실행 여부를 확인하세요."), None
    return row(check, True, network), network


def core_network(core):
    check = "Core 연결과 네트워크"
    try:
        chain = core.read("getblockchaininfo")["chain"]
    except NODE_ERRORS:
        return row(check, False, "조회 계정으로 getblockchaininfo를 읽지 못했습니다.",
                   "운영자가 core-rpc.conf를 Core 설정에 반영하고 Core를 재시작했는지, RPC 주소를 확인하세요."), None
    network = "mainnet" if chain == "main" else chain
    return row(check, True, network), network


def networks_equal(lnd_net, core_net, recorded=None):
    check = "두 노드의 네트워크 일치"
    if lnd_net is None or core_net is None:
        return row(check, False, "두 노드 중 하나를 읽지 못해 비교할 수 없습니다.", "위의 연결 실패부터 해결하세요.")
    if lnd_net != core_net:
        return row(check, False, f"LND {lnd_net}, Core {core_net}",
                   "같은 네트워크의 LND와 Core를 지정해 nrk init을 새 폴더로 다시 실행하세요.")
    if recorded and recorded != lnd_net:
        return row(check, False, f"설치 기록 {recorded}, 현재 노드 {lnd_net}",
                   "설치할 때 고른 네트워크의 노드에 연결하거나 새 폴더로 다시 설치하세요.")
    return row(check, True, lnd_net)


def read_scope(raw):
    check = "조회 매커룬 권한 범위"
    try:
        assert_read_only(raw)
    except ValueError:
        return row(check, False, "허용된 읽기 범위를 벗어난 권한이 있습니다.",
                   "nrk init이 발급한 조회 매커룬 또는 안내한 진단 전용 매커룬으로 바꾸세요.")
    return row(check, True, "읽기 전용")


def _mode_problems(paths, bad):
    problems = []
    for path in paths:
        try:
            mode = Path(path).stat().st_mode
        except OSError:
            problems.append(f"{Path(path).name}(없음)")
            continue
        if bad(mode):
            problems.append(f"{Path(path).name}({oct(mode & 0o777)})")
    return problems


def agent_files(paths):
    """Agent files: the shared group can read them, other users cannot."""
    problems = _mode_problems(paths, lambda mode: not mode & 0o040 or mode & 0o007)
    if problems:
        return row("에이전트 파일 권한", False, ", ".join(problems),
                   "에이전트 폴더는 750, 파일은 640과 공유 그룹으로 맞추세요.")
    return row("에이전트 파일 권한", True, "그룹 읽기 가능, 다른 사용자 차단")


def owner_files(paths):
    problems = _mode_problems(paths, lambda mode: mode & 0o077)
    if problems:
        return row("운영자 파일 권한", False, ", ".join(problems),
                   "운영자 폴더는 700, 파일은 600으로 맞추세요.")
    return row("운영자 파일 권한", True, "운영자만 접근 가능")


def executor_scope(raw):
    check = "실행기 매커룬 권한 범위"
    try:
        granted = set(macaroon_permissions(raw))
    except (ValueError, IndexError, TypeError, OverflowError):
        granted = None
    if granted is None or not granted <= EXECUTOR_PERMISSIONS:
        return row(check, False, "실행기 작업 목록 밖의 권한이 있거나 해석할 수 없습니다.",
                   "admin.macaroon 대신 nrk init이 발급한 executor.macaroon을 사용하세요.")
    return row(check, True, f"허용 작업 {len(granted)}개 이내")


def distinct_users(owner_uid, agent_uid, agent_groups, shared_gid):
    check = "운영자와 에이전트 계정 분리"
    if agent_uid is None:
        return row(check, False, "에이전트 계정을 확인하지 못했습니다.", "--agent-user로 에이전트 OS 계정을 지정하세요.")
    if agent_uid in {0, owner_uid}:
        return row(check, False, "에이전트가 운영자 또는 root 계정입니다.",
                   "에이전트 전용 일반 계정을 만들고 새 폴더로 nrk init을 다시 실행하세요.")
    if shared_gid not in agent_groups:
        return row(check, False, "에이전트 계정이 에이전트 폴더 그룹에 없습니다.",
                   "에이전트 계정을 공유 그룹에 추가하세요.")
    return row(check, True, f"운영자 uid {owner_uid}, 에이전트 uid {agent_uid}")


def write_lock(network, lnd):
    """Mainnet must refuse every write and payment. Only guards are called, never a write."""
    check = "메인넷 쓰기·지급 잠금"
    if network is None:
        return row(check, False, "네트워크를 확인하지 못했습니다.", "위의 연결 실패부터 해결하세요.")
    if network in TEST_CHAINS:
        return row(check, True, f"{network}: 운영자 승인 뒤 실행기만 쓰기 가능")
    locked = []
    for guard in (lnd.require_test_network, lnd.require_regtest):
        try:
            guard()
        except ValueError:
            locked.append(True)
        except NODE_ERRORS:
            return row(check, False, "잠금 확인 중 노드를 읽지 못했습니다.", "LND 연결을 확인하세요.")
    if len(locked) != 2:
        return row(check, False, "메인넷에서 쓰기 또는 지급이 열려 있습니다.", "이 설정을 쓰지 말고 운영자에게 알리세요.")
    return row(check, True, "메인넷: 쓰기와 지급 잠김")


def account(name=None, uid=None):
    """Seam for tests: (uid, group ids) of the agent account."""
    user = pwd.getpwnam(name) if name is not None else pwd.getpwuid(uid)
    return user.pw_uid, os.getgrouplist(user.pw_name, user.pw_gid)


def run(agent_config, owner_config=None, agent_user=None):
    rows = []
    try:
        data, lnd, core = config(agent_config)
    except NODE_ERRORS:
        return [row("에이전트 설정 읽기", False, "agent.json을 읽지 못했습니다.",
                    "nrk init이 만든 agent.json 경로를 지정하세요.")]
    lnd_row, lnd_net = lnd_network(lnd)
    core_row, core_net = core_network(core)
    rows += [lnd_row, core_row, networks_equal(lnd_net, core_net, data.get("network"))]
    try:
        rows.append(read_scope(lnd.read_mac.read_bytes()))
    except OSError:
        rows.append(row("조회 매커룬 권한 범위", False, "조회 매커룬을 읽지 못했습니다.",
                        "에이전트 계정에서 실행하거나 파일 경로를 확인하세요."))
    agent_dir = Path(agent_config).resolve().parent
    rows.append(agent_files([agent_dir, Path(agent_config), lnd.cert, lnd.read_mac, core.credential]))
    rows.append(write_lock(lnd_net, lnd))
    if owner_config is None:
        return rows
    try:
        owner_data, owner_lnd, owner_core = config(owner_config, owner=True)
        owner_uid = Path(owner_config).stat().st_uid
        shared_gid = agent_dir.stat().st_gid
    except NODE_ERRORS:
        rows.append(row("운영자 설정 읽기", False, "executor.json을 읽지 못했습니다.",
                        "운영자 계정에서 nrk init이 만든 executor.json을 지정하세요."))
        return rows
    owner_dir = Path(owner_config).resolve().parent
    rows.append(owner_files([owner_dir, Path(owner_config), owner_lnd.admin_mac,
                             owner_core.owner_credential]))
    try:
        rows.append(executor_scope(owner_lnd.admin_mac.read_bytes()))
    except OSError:
        rows.append(row("실행기 매커룬 권한 범위", False, "실행기 매커룬을 읽지 못했습니다.",
                        "운영자 계정에서 실행하세요."))
    try:
        if agent_user is not None:
            agent_uid, groups = account(name=agent_user)
        elif isinstance(owner_data.get("agent_uid"), int):
            agent_uid, groups = account(uid=owner_data["agent_uid"])
        else:
            agent_uid, groups = None, []
    except KeyError:
        agent_uid, groups = None, []
    rows.append(distinct_users(owner_uid, agent_uid, groups, shared_gid))
    return rows


def main(agent_config, owner_config=None, agent_user=None):
    rows = run(agent_config, owner_config, agent_user)
    for item in rows:
        print(line(item))
    return 0 if rows and all(item["ok"] for item in rows) else 1
