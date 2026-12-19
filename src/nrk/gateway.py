"""Case-scoped helper protocol with explicit response projections."""

import hashlib
import hmac
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .permissions import HELPER_READS
from .rpc import RPCError


def pseudonym(key, kind, value):
    digest = hmac.new(key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()
    return f"{kind}-{digest[:24]}"


def project_read(name, data, key):
    if name == "GetInfo":
        return {
            "node": pseudonym(key, "node", data["identity_pubkey"]),
            "synced_to_chain": data["synced_to_chain"] is True,
            "block_height": int(data["block_height"]),
            "addresses": [
                pseudonym(key, "address", uri.rsplit("@", 1)[-1])
                for uri in data.get("uris", [])
            ],
        }

    def channel(raw):
        return {
            "channel": pseudonym(key, "channel", raw["channel_point"]),
            "peer": pseudonym(key, "node", raw["remote_pubkey"] if "remote_pubkey" in raw
                              else raw["remote_node_pub"]),
        }

    if name == "ListChannels":
        return {"channels": [
            {**channel(row), "active": row.get("active") is True}
            for row in data.get("channels", [])
        ]}
    if name == "PendingChannels":
        return {
            field: [channel(row["channel"]) for row in data.get(field, [])]
            for field in ("pending_open_channels", "pending_force_closing_channels",
                          "waiting_close_channels")
        }
    raise ValueError("허용되지 않은 사건 조회입니다.")


def helper_request(url, token, action, proposal=None):
    endpoint = urlsplit(url)
    if (endpoint.scheme not in {"http", "https"} or not endpoint.hostname
            or endpoint.username is not None or endpoint.path not in {"", "/"}
            or endpoint.query or endpoint.fragment
            or (endpoint.scheme == "http" and endpoint.hostname not in {"127.0.0.1", "::1"})
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)):
        raise ValueError("사건 창구 주소와 접근 파일을 확인하세요.")
    try:
        with httpx.Client(base_url=url, trust_env=False, timeout=10,
                          headers={"Authorization": f"Bearer {token}"}) as client:
            if action in HELPER_READS and proposal is None:
                response = client.get(f"/read/{action}")
            elif action in ("terms", "settlement", "result") and proposal is None:
                response = client.get(f"/{action}")
            elif action == "propose" and isinstance(proposal, dict):
                response = client.post("/proposal", json=proposal)
            elif action == "invoice" and isinstance(proposal, dict):
                response = client.post("/invoice", json=proposal)
            else:
                raise ValueError("허용되지 않은 사건 요청입니다.")
            response.raise_for_status()
            return response.json()
    except httpx.HTTPStatusError as exc:
        # The executor's refusal text is written for the helper and carries no node data.
        try:
            reason = exc.response.json().get("오류")
        except ValueError:
            reason = None
        operation = f"사건 창구: {reason}" if isinstance(reason, str) else "사건 창구"
        raise RPCError(operation, exc.response.status_code) from None
    except httpx.RequestError:
        raise RPCError("사건 창구") from None


def helper_send_invoice(url, token, lnd, *, record):
    """Read the terms, create the hold invoice on the helper's own node, post it.

    record keeps the invoice's payment hash so settle acts only on this invoice."""
    from .settlement import helper_invoice

    terms = helper_request(url, token, "terms")
    request = helper_invoice(lnd, terms)
    Path(record).write_text(terms["payment_hash"])
    helper_request(url, token, "invoice", {"payment_request": request})
    return {"접수": True, "sats": terms["sats"], "payment_hash": terms["payment_hash"]}


def helper_settle(url, token, lnd, *, expected, wait=120, poll=0.5):
    """Wait for the owner's decision, then settle or cancel the helper's own invoice.

    expected is the hash of the invoice this helper created; any other is refused."""
    from .settlement import helper_finish

    deadline = time.monotonic() + wait
    while True:
        settlement = helper_request(url, token, "settlement")
        if settlement.get("state") != "pending" or time.monotonic() >= deadline:
            break
        time.sleep(poll)
    digest = settlement.get("payment_hash")
    if digest != expected:
        raise ValueError("정산 결제 해시가 내가 만든 인보이스와 다릅니다. 아무것도 하지 않았습니다.")
    state = helper_finish(lnd, digest, settlement)
    # Released: the owner's HTLC reaches this node a moment after the owner sees it held.
    accept_by = time.monotonic() + 15
    while settlement["state"] == "released" and state == "OPEN" and time.monotonic() < accept_by:
        time.sleep(poll)
        state = helper_finish(lnd, digest, settlement)
    return {"정산": settlement["state"], "인보이스": state}
