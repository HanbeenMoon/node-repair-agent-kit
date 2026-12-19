"""Read-only checks for the initial node repair scope."""

from pathlib import Path
from shutil import disk_usage

from .rpc import RPCError


def assess(lnd, core, data_dir=None, registered_peer=None):
    try:
        chain = core.read("getblockchaininfo")
        network = core.read("getnetworkinfo")
    except (RPCError, OSError, ValueError):
        chain = network = None
    try:
        info = lnd.read("GetInfo")
        channels = lnd.read("ListChannels").get("channels", [])
        peers = {row["pub_key"] for row in lnd.read("ListPeers").get("peers", [])}
        pending = lnd.read("PendingChannels")
    except (RPCError, OSError, ValueError):
        info = channels = peers = pending = None
    try:
        free = disk_usage(Path(data_dir)).free if data_dir else None
    except OSError:
        free = None

    core_synced = (chain is not None and network.get("networkactive") is True
                   and chain["initialblockdownload"] is False
                   and chain["blocks"] == chain["headers"])
    lnd_synced = (info is not None and chain is not None and info["synced_to_chain"] is True
                  and info["block_height"] == chain["blocks"])
    inactive = [channel for channel in channels or [] if not channel["active"]]
    offline = [channel for channel in inactive if channel["remote_pubkey"] not in peers]
    if pending is None:
        pending_counts = None
    else:
        pending_counts = {
            kind: len(pending.get(kind, []))
            for kind in ("pending_open_channels", "pending_closing_channels",
                         "pending_force_closing_channels", "waiting_close_channels")
        }
    return {
        "core_sync": {
            "success": core_synced, "rpc_available": chain is not None,
            "network_active": network.get("networkactive") if network is not None else None,
            "peer_count": network.get("connections") if network is not None else None,
            "free_bytes": free, "blocks": chain["blocks"] if chain is not None else None,
            "headers": chain["headers"] if chain is not None else None,
            "repair": ("enable_core_network" if network is not None
                       and network.get("networkactive") is False else None),
            "escalation": "RPC 연결, 피어 수, 데이터 디스크 여유와 헤더 대비 블록 높이를 확인하세요.",
        },
        "lnd_chain_sync": {
            "success": lnd_synced, "rpc_available": info is not None,
            "height": info["block_height"] if info is not None else None,
            "escalation": "Core가 응답하고 동기화된 뒤에도 높이가 다르면 LND의 Core 연결을 확인하세요.",
        },
        "inactive_channels": {
            "success": channels is not None and not inactive,
            "disconnected_peer": len(offline) if channels is not None else None,
            "connected_peer": len(inactive) - len(offline) if channels is not None else None,
            "repair": ("reconnect_peer" if registered_peer and inactive
                       and {row["remote_pubkey"] for row in offline}
                       == {row["remote_pubkey"] for row in inactive}
                       == {registered_peer.split("@", 1)[0]} else None),
            "escalation": "상대 연결이 없으면 상대에게 확인을 요청할 수 있습니다. "
                          "연결된 상태에서 비활성이면 운영자가 양쪽 채널 상태를 확인하세요.",
        },
        "pending_channels": {
            "success": pending_counts is not None and not any(pending_counts.values()),
            "counts": pending_counts,
            "escalation": "개설은 거래 확인을 기다립니다. 종료가 지연되면 상대 운영자와 거래 상태를 확인하세요.",
        },
    }
