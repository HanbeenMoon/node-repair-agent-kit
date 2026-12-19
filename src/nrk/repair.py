"""Deterministic diagnosis, redacted cards and owner-approved repairs."""
import base64
import hashlib
import json
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

PENDING = {
    "pending_open": "pending_open_channels",
    "pending_force_close": "pending_force_closing_channels",
    "waiting_close": "waiting_close_channels",
}
SYMPTOMS = {
    "core.network_disabled": "비트코인 노드의 네트워크가 꺼져 있습니다.",
    "ln.disconnected_known_peer": "등록된 상대와 라이트닝 연결이 끊겼습니다.",
    "ln.channels_inactive": "비활성 채널의 상대 연결을 확인해야 합니다.",
    "ln.pending_open": "채널 개설이 확인을 기다리고 있습니다.",
    "ln.stuck_pending": "채널 종료 상태를 운영자가 확인해야 합니다.",
    "ln.not_synced_to_chain": "라이트닝 노드가 체인과 동기화되지 않았습니다.",
}
CASE_FAULTS = ("ln.channels_inactive", "ln.pending_open")
CHECK = "지정한 채널 양쪽 활성, 같은 체인 높이, 기존 채널·노드 유지, 합의 삯 이내 잔액 감소"
DENIED = {
    "force_close", "closechannel", "closeallchannels", "abandonchannel",
    "restore_backup", "restorechanbackup", "restore_channel_backups",
    "wallet_send", "sendcoins", "sendmany", "payinvoice", "seed_export",
    "macaroon_admin", "bakemacaroon", "deletemacaroonid", "payout_address_change",
}
LOG_LABELS = {
    "Disconnected from peer": "라이트닝 로그: 상대 연결 종료",
    "Lost peer": "라이트닝 로그: 상대 연결 종료",
    "SetNetworkActive: false": "비트코인 로그: 네트워크 비활성화",
    "ChannelPoint": "라이트닝 로그: 채널 처리 기록",
}


def log_excerpt(paths):
    labels = []
    for path in paths:
        with Path(path).open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 65_536))
            for line in stream.read().decode(errors="replace").splitlines()[-200:]:
                labels.extend(label for match, label in LOG_LABELS.items() if match in line)
    return list(dict.fromkeys(labels))[:40]


def channel_state(lnd):
    info = lnd.read("GetInfo")
    channels = lnd.read("ListChannels").get("channels", [])
    pending = lnd.read("PendingChannels")
    wallet = lnd.read("WalletBalance")
    return info, channels, pending, wallet


def faults(lnd, core, trusted_peer=None):
    info, channels, pending, _ = channel_state(lnd)
    chain = core.read("getblockchaininfo")
    network = core.read("getnetworkinfo")
    found = []
    if network.get("networkactive") is False:
        found.append("core.network_disabled")
    if not info["synced_to_chain"] or abs(info["block_height"] - chain["blocks"]) > 1:
        found.append("ln.not_synced_to_chain")
    inactive = [ch for ch in channels if not ch["active"]]
    if inactive:
        connected = {p["pub_key"] for p in lnd.read("ListPeers").get("peers", [])}
        if (trusted_peer and {ch["remote_pubkey"] for ch in inactive} == {trusted_peer}
                and trusted_peer not in connected):
            found.append("ln.disconnected_known_peer")
        else:
            found.append("ln.channels_inactive")
    if pending.get("pending_open_channels"):
        found.append("ln.pending_open")
    if pending.get("pending_force_closing_channels") or pending.get("waiting_close_channels"):
        found.append("ln.stuck_pending")
    return found


def channel_counts(channels, pending):
    return {
        "active": sum(ch["active"] for ch in channels),
        "inactive": sum(not ch["active"] for ch in channels),
        **{name: len(pending.get(key, [])) for name, key in PENDING.items()},
    }


def _bucket(amount):
    if amount < 100_000:
        return "<100k"
    if amount < 1_000_000:
        return "100k–1M"
    if amount <= 10_000_000:
        return "1M–10M"
    return ">10M"


def _digest(value):
    payload = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def build_card(lnd, core, fault, *, logs=(), since=None):
    if fault not in CASE_FAULTS:
        raise ValueError("현재 지원하는 사건은 비활성 채널과 개설 대기 채널입니다.")
    info, channels, pending, wallet = channel_state(lnd)
    counts = channel_counts(channels, pending)
    if not counts["inactive" if fault == "ln.channels_inactive" else "pending_open"]:
        raise ValueError("현재 상태에서 해당 장애를 확인할 수 없습니다.")
    version = info["version"].split()[0]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-beta)?", version):
        version = ""
    card = {
        "fault_type": fault,
        "symptom": SYMPTOMS[fault],
        "stack": {"lnd": version, "core": int(core.read("getnetworkinfo")["version"]),
                  "pruned": bool(core.read("getblockchaininfo")["pruned"])},
        "since": (since or datetime.now(UTC)).astimezone(UTC).replace(
            minute=0, second=0, microsecond=0).isoformat(),
        "funds_at_stake": {
            "onchain": _bucket(int(wallet["total_balance"])),
            "channel_local": _bucket(sum(int(ch["local_balance"]) for ch in channels)),
            "limbo": _bucket(int(pending["total_limbo_balance"])),
        },
        "channels": counts,
        "log_excerpt": log_excerpt(logs),
        "tried": [],
        "backup_state": {"scb_exported": None, "seed_offline": None},
        "criteria_proposed": CHECK,
        "language": "ko",
    }
    return {"case_id": _digest(card), **card}


def propose(card):
    content = dict(card)
    case_id = content.pop("case_id", None)
    fault = content.get("fault_type")
    if case_id != _digest(content) or fault not in CASE_FAULTS:
        raise ValueError("사건 번호나 장애 종류를 확인할 수 없습니다.")
    return {"case_id": case_id, "template": "reconnect_peer" if fault == "ln.channels_inactive"
            else "check_pending_open"}


@dataclass(frozen=True)
class Action:
    template: str
    display: str
    peer_key: str | None = None
    host: str | None = None


def plan(template, registered_peer=None, address=None):
    if template in DENIED:
        raise ValueError("자금·백업 복구·권한 관리 명령은 차단됩니다.")
    if template == "update_peer_address":
        from .rpc import peer_address
        key, _ = peer_address(registered_peer or "")
        # Only host:port is supplied; the registered public key is never editable.
        if not isinstance(address, str) or "@" in address:
            raise ValueError("새 주소는 host:port 형식이어야 합니다.")
        _, host = peer_address(f"{key}@{address}")
        return Action(template, f"등록된 상대의 공개키는 그대로 두고 새 주소로 연결 요청 "
                      f"(ConnectPeer {key}@{host}). 재검사를 통과해야 새 주소를 등록하며 "
                      "실패하면 기존 주소를 그대로 둡니다.", key, host)
    if template == "reconnect_peer":
        from .rpc import peer_address
        key, host = peer_address(registered_peer or "")
        return Action(template, f"등록된 상대에 연결 요청 (ConnectPeer {key}@{host}). "
                      "채널이나 잔액은 그대로 두며 연결은 운영자가 끊을 수 있습니다.", key, host)
    if template == "enable_core_network":
        return Action(template, "네트워크 꺼짐 → 켜짐 (setnetworkactive true). 원래 상태로 끌 수 있습니다.")
    if template == "check_pending_open":
        return Action(template, "개설 대기 상태를 다시 읽습니다 (PendingChannels). 노드 상태 변경 없음.")
    raise ValueError("등록된 수리 명령만 사용할 수 있습니다.")


def export_backup(lnd, directory):
    if not directory or not Path(directory).is_dir():
        raise ValueError("채널 백업 폴더를 지정하세요.")
    data = lnd.owner("GET", "/v1/channels/backup")["multi_chan_backup"]
    payload = base64.b64decode(data["multi_chan_backup"], validate=True)
    if not payload:
        raise ValueError("채널 백업이 비어 있습니다.")
    with tempfile.NamedTemporaryFile(prefix="channel-", suffix=".backup", dir=directory,
                                     delete=False) as stream:
        stream.write(payload)
        return Path(stream.name)


def _execute(action, lnd, core, backup_dir):
    if action.template == "enable_core_network":
        core.enable_network()
    elif action.template == "check_pending_open":
        lnd.read("PendingChannels")
    elif action.template in ("reconnect_peer", "update_peer_address"):
        export_backup(lnd, backup_dir)
        lnd.owner("POST", "/v1/peers", {
            "addr": {"pubkey": action.peer_key, "host": action.host}, "perm": False,
        })
    else:
        raise ValueError("등록된 수리 명령만 사용할 수 있습니다.")


def self_repair(lnd, core, backup_dir, *, trusted_peer=None, apply=False, show=print):
    from .rpc import peer_address
    key = peer_address(trusted_peer)[0] if trusted_peer else None
    found = faults(lnd, core, trusted_peer=key)
    actions = []
    for fault, template in (("core.network_disabled", "enable_core_network"),
                            ("ln.disconnected_known_peer", "reconnect_peer")):
        if fault in found:
            action = plan(template, trusted_peer)
            show(action.display)
            if apply:
                _execute(action, lnd, core, backup_dir)
            actions.append(template)
    return actions


def execute_proposal(card, proposal, lnd, core, backup_dir, *, registered_peer, approve):
    if not isinstance(proposal, dict) or set(proposal) != {"case_id", "template"}:
        raise ValueError("허용된 제안 형식이 아닙니다.")
    template = proposal["template"]
    if not isinstance(template, str):
        raise ValueError("허용된 제안 형식이 아닙니다.")
    action = plan(template, registered_peer)
    if proposal != propose(card):
        raise ValueError("사건에 허용된 제안이 아닙니다.")
    if approve(action) is not True:
        return False
    _execute(action, lnd, core, backup_dir)
    return True
