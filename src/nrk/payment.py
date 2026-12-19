"""Owner holds the secret until the agreed node checks pass."""
import base64
import hashlib
import json
import os
import re
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from .permissions import HELPER_READS, assert_read_only
from .repair import CASE_FAULTS, channel_state, execute_proposal, propose
from .rpc import RPCError

CLTV_DELTA = 80
# LND's default hold expiry delta plus one block for the final observation.
BLOCK_MARGIN = 19


def _encoded(value):
    return base64.b64encode(value).decode()


def issue_grant(lnd, destination, seconds):
    if type(seconds) is not int or not 1 <= seconds <= 86_400:
        raise ValueError("읽기 권한은 1초부터 24시간까지 설정할 수 있습니다.")
    target = Path(destination)
    # Reserve a new private file so an existing credential is never replaced.
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    root = secrets.randbits(63) or 1
    try:
        lnd.bake(root, seconds, target, HELPER_READS)
        assert_read_only(target.read_bytes(), helper=True)
    except Exception:
        lnd.revoke(root)
        raise
    return root


def _state(lnd):
    info, channels, pending, wallet = channel_state(lnd)
    points = frozenset(ch["channel_point"] for ch in channels)
    active = frozenset(ch["channel_point"] for ch in channels if ch["active"])
    funds = (int(wallet["total_balance"]) + int(pending["total_limbo_balance"])
             + sum(int(ch["local_balance"]) + (int(ch["commit_fee"]) if ch["initiator"] else 0)
                   for ch in channels))
    return info, points, active, funds, pending


@dataclass(frozen=True)
class Terms:
    case_id: str
    channel_point: str
    sats: int
    verify_seconds: int

    def __post_init__(self):
        if (not re.fullmatch(r"[a-f0-9]{64}:[0-9]+", self.channel_point)
                or type(self.sats) is not int or not 1 <= self.sats <= 100_000
                or type(self.verify_seconds) is not int or not 1 <= self.verify_seconds <= 60):
            raise ValueError("대상 채널, 삯 또는 확인 시간이 regtest 범위를 벗어났습니다.")


def _send(payer, invoice, seconds):
    try:
        with payer._client(payer.admin_mac.read_bytes()) as client:
            with client.stream("POST", "/v2/router/send",
                               timeout=seconds + 5, json={
                                   "payment_request": invoice, "timeout_seconds": seconds,
                                   "fee_limit_sat": "0",
                               }) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    if line:
                        body = json.loads(line)
                        status = body.get("result", {}).get("status")
                        if status in {"SUCCEEDED", "FAILED"}:
                            return status
    except Exception:
        raise RPCError("홀드 인보이스 결제 결과") from None
    raise RPCError("홀드 인보이스 결제 결과")


def run_case(card, proposal, terms, lnd, core, helper, backup_dir, *,
             registered_peer, approve, report=print, agreement=None, signing_keys=None, journal=None):
    """Run a single local case, with both LND interfaces on regtest."""
    if terms.case_id != card.get("case_id") or card.get("fault_type") not in CASE_FAULTS:
        raise ValueError("사건과 확인 조건이 일치하지 않습니다.")
    if proposal != propose(card):
        raise ValueError("사건에 허용된 제안이 아닙니다.")
    if any(value is not None for value in (agreement, signing_keys, journal)):
        if agreement is None or signing_keys is None or journal is None:
            raise ValueError("서명한 합의와 지급 기록 설정이 모두 필요합니다.")
        agreement.verify(terms, proposal, *signing_keys)
    lnd.require_regtest()
    helper.require_regtest()
    if core.read("getblockchaininfo")["chain"] != "regtest":
        raise ValueError("로컬 비트코인 regtest가 필요합니다.")
    if not lnd.admin_mac or not helper.admin_mac:
        raise ValueError("주인과 수취 노드의 로컬 결제 권한이 필요합니다.")
    before, channels, active, funds, pending = _state(lnd)
    counterparty = helper.read("GetInfo")
    if before["identity_pubkey"] == counterparty["identity_pubkey"]:
        raise ValueError("주인 노드와 상대 노드는 서로 달라야 합니다.")
    channel = terms.channel_point
    pending_points = {p["channel"]["channel_point"] for p in pending["pending_open_channels"]}
    if card["fault_type"] == "ln.pending_open":
        relevant = channel in pending_points
    else:
        from .rpc import peer_address
        key, _ = peer_address(registered_peer or "")
        relevant = (channel in channels - active and
                    any(ch["channel_point"] == channel and ch["remote_pubkey"] == key
                        for ch in lnd.read("ListChannels")["channels"]))
    if not relevant:
        raise ValueError("대상 채널에서 사건의 장애를 확인할 수 없습니다.")
    report(f"합의 조건: 지정 채널이 양쪽에서 활성이고 동기화되면 {terms.sats}사토시를 지급합니다.")
    if not execute_proposal(card, proposal, lnd, core, backup_dir,
                            registered_peer=registered_peer, approve=approve):
        report("승인되지 않아 사건을 종료합니다.")
        return "REJECTED"

    # The helper receives only the hash until the verifier authorizes settlement.
    preimage = secrets.token_bytes(32)
    payment_hash = hashlib.sha256(preimage).digest()
    if journal is not None:
        journal.save(terms, counterparty["identity_pubkey"], preimage)
    hash_body = {"payment_hash": _encoded(payment_hash)}
    return _hold(helper, lnd, core, terms, before, channels, funds,
                 preimage, hash_body, report)


def _hold(helper, payer, core, terms, before, channels, funds, preimage, hash_body, report,
          *, on_accept=None):
    """Optional repair runs once after ACCEPTED. A false result cancels the hold."""
    invoice_path = f"/v1/invoice/{_hash_hex(hash_body)}"
    with ThreadPoolExecutor(max_workers=1) as workers:
        sender = None
        settled = False
        try:
            invoice = helper.owner("POST", "/v2/invoices/hodl", {
                "hash": hash_body["payment_hash"], "value": str(terms.sats),
                "cltv_expiry": str(CLTV_DELTA), "expiry": "120",
            })
            sender = workers.submit(_send, payer, invoice["payment_request"], terms.verify_seconds + 15)
            deadline = time.monotonic() + 15
            accepted = False
            while True:
                held = helper.owner("GET", invoice_path)
                height = core.read("getblockchaininfo")["blocks"]
                if held["state"] == "ACCEPTED":
                    if not accepted:
                        deadline = time.monotonic() + terms.verify_seconds
                        report("삯이 잠겼습니다. 노드 상태를 확인합니다.")
                        if on_accept is not None and not on_accept():
                            break
                    accepted = True
                    expiries = [int(htlc["expiry_height"]) for htlc in held["htlcs"]
                                if htlc["state"] == "ACCEPTED"]
                    if not expiries or min(expiries) - height <= BLOCK_MARGIN:
                        break
                    if _verified(payer, helper, terms, before, channels, funds, height):
                        if (time.monotonic() <= deadline and
                                min(expiries) - core.read("getblockchaininfo")["blocks"] > BLOCK_MARGIN):
                            try:
                                helper.owner("POST", "/v2/invoices/settle",
                                             {"preimage": _encoded(preimage)})
                            except RPCError:
                                if helper.owner("GET", invoice_path)["state"] != "SETTLED":
                                    raise
                            settled = True
                        break
                if time.monotonic() >= deadline or sender.done():
                    break
                time.sleep(0.25)
        finally:
            if not settled:
                # Cancel even if add/send failed after a request reached the server.
                # Unknown invoice is possible when create itself failed.
                try:
                    helper.owner("POST", "/v2/invoices/cancel", hash_body)
                except RPCError as exc:
                    if sender is not None or exc.status != 404:
                        raise
        status = sender.result() if sender is not None else None
        final = helper.owner("GET", invoice_path)["state"]
        if settled and status == "SUCCEEDED" and final == "SETTLED":
            report("조건을 확인해 삯을 지급했습니다.")
            return "SETTLED"
        if not settled and status == "FAILED" and final == "CANCELED":
            report("조건이 충족되지 않아 잠긴 삯을 취소했습니다.")
            return "CANCELED"
        raise RPCError("홀드 인보이스 최종 상태")


def _hash_hex(hash_body):
    return base64.b64decode(hash_body["payment_hash"]).hex()


def _verified(payer, helper, terms, before, channels, funds, height):
    info, current, active, balance, _ = _state(payer)
    peer, _, peer_active, _, _ = _state(helper)
    return (terms.channel_point in active & peer_active
            and info["identity_pubkey"] == before["identity_pubkey"]
            and channels <= current and balance >= funds - terms.sats
            and all(node["synced_to_chain"] and node["block_height"] == height
                    for node in (info, peer)))


def recover_hold(helper, journal, case_id):
    """Cancel a local regtest hold with the receiver credential and retained journal key."""
    helper.require_regtest()
    receiver, payment_hash = journal.pending(case_id)
    if helper.read("GetInfo")["identity_pubkey"] != receiver:
        raise ValueError("지급 기록에 있는 수취 노드와 일치하지 않습니다.")
    invoice_path = f"/v1/invoice/{payment_hash.hex()}"
    state = helper.owner("GET", invoice_path)["state"]
    if state in {"OPEN", "ACCEPTED"}:
        try:
            helper.owner("POST", "/v2/invoices/cancel", {"payment_hash": _encoded(payment_hash)})
        except RPCError:
            if helper.owner("GET", invoice_path)["state"] != "CANCELED":
                raise
        state = helper.owner("GET", invoice_path)["state"]
    if state not in {"SETTLED", "CANCELED"}:
        raise RPCError("중단된 지급의 최종 상태")
    return state
