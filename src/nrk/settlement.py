"""Paid case without shared admin credentials.

The owner side (Offer) touches only the owner's LND and Core. The helper side
(helper_invoice, helper_finish) touches only the helper's LND. The owner keeps
the preimage until its own view of the nodes passes the agreed check.
"""
import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path

from .payment import BLOCK_MARGIN, CLTV_DELTA, _state
from .permissions import RECEIVER_PERMISSIONS, macaroon_permissions
from .rpc import Lnd, RPCError

LOG = logging.getLogger("nrk.settlement")
CRITERION = "owner-view-active-synced-preserve-channels-and-balance-v1"
MAX_CLTV = 144
# The invoice must outlive approval, the hold and the verification window.
MIN_INVOICE_SECONDS = 60
_HEX32 = re.compile(r"[a-f0-9]{64}")
_PUBKEY = re.compile(r"0[23][a-f0-9]{64}")
_POINT = re.compile(r"[a-f0-9]{64}:[0-9]+")


def _encoded(raw):
    return base64.b64encode(raw).decode()


def _sats(value):
    return type(value) is int and 1 <= value <= 100_000


def _verify_seconds(value):
    return type(value) is int and 1 <= value <= 60


class Offer:
    """Owner side of one paid case. Thread-safe; sends at most one payment."""

    def __init__(self, lnd, core, *, sats: int, verify_seconds: int, receiver: str,
                 audit=None, channel_point: str | None = None, seconds: int = 3_600,
                 settle_seconds: float = 30):
        if not _sats(sats) or not _verify_seconds(verify_seconds):
            raise ValueError("삯 또는 확인 시간이 regtest 범위를 벗어났습니다.")
        if not isinstance(receiver, str) or not _PUBKEY.fullmatch(receiver):
            raise ValueError("수취 노드 공개키가 필요합니다.")
        if channel_point is not None and not _POINT.fullmatch(channel_point):
            raise ValueError("대상 채널 형식이 아닙니다.")
        if type(seconds) is not int or not 60 <= seconds <= 86_400 or not 0 < settle_seconds <= 600:
            raise ValueError("사건 조건의 시간 범위를 확인하세요.")
        self.lnd = lnd
        self.core = core
        self.sats = sats
        self.verify_seconds = verify_seconds
        self.receiver = receiver
        self.channel_point = channel_point
        self.settle_seconds = settle_seconds
        self.expires_at = int(time.time()) + seconds
        self._audit = audit
        self._preimage = secrets.token_bytes(32)
        self.payment_hash = hashlib.sha256(self._preimage).hexdigest()
        self._cond = threading.Condition()
        self._status = "none"
        self._request = None
        self._baseline = None
        self._attempted = False
        self._sent = False
        self._streaming = False
        self._payment = None
        self._held_at = None
        self._expiry_height = None
        self._deciding = False
        self._decision = None

    def __repr__(self):
        return f"Offer(payment_hash={self.payment_hash}, sats={self.sats}, status={self.status})"

    @property
    def status(self) -> str:
        with self._cond:
            return self._status

    def terms(self) -> dict:
        return {"sats": self.sats, "payment_hash": self.payment_hash, "criterion": CRITERION,
                "verify_seconds": self.verify_seconds, "expires_at": self.expires_at}

    def attach(self, payment_request: str) -> None:
        with self._cond:
            if self._request is not None or self._status != "none":
                raise ValueError("이 사건에는 이미 인보이스가 있습니다.")
        try:
            decoded = self.lnd.decode_invoice(payment_request)
        except RPCError:
            raise ValueError("인보이스를 해석할 수 없습니다.") from None
        self._check_invoice(decoded)
        with self._cond:
            if self._request is not None or self._status != "none":
                raise ValueError("이 사건에는 이미 인보이스가 있습니다.")
            self._request = payment_request
            self._status = "invoice"

    def _check_invoice(self, decoded):
        try:
            payment_hash = decoded["payment_hash"]
            msat = int(decoded.get("num_msat") or 0)
            sat = int(decoded.get("num_satoshis") or 0)
            destination = decoded["destination"]
            remaining = int(decoded["timestamp"]) + int(decoded["expiry"]) - time.time()
            cltv = int(decoded["cltv_expiry"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("인보이스 내용을 확인할 수 없습니다.") from None
        if payment_hash != self.payment_hash:
            raise ValueError("인보이스의 결제 해시가 사건 조건과 다릅니다.")
        if msat != self.sats * 1000 or sat != self.sats:
            raise ValueError("인보이스 금액이 합의한 삯과 다릅니다.")
        if destination != self.receiver:
            raise ValueError("인보이스 수취 노드가 등록된 상대 노드가 아닙니다.")
        if remaining < self.verify_seconds + MIN_INVOICE_SECONDS:
            raise ValueError("인보이스가 곧 만료됩니다.")
        if not BLOCK_MARGIN < cltv <= MAX_CLTV:
            raise ValueError("인보이스의 만료 블록 수가 허용 범위를 벗어났습니다.")

    def baseline(self) -> None:
        self.lnd.require_regtest()
        if self.core.read("getblockchaininfo")["chain"] != "regtest":
            raise ValueError("로컬 비트코인 regtest가 필요합니다.")
        info, points, _, funds, _ = _state(self.lnd)
        if info["identity_pubkey"] == self.receiver:
            raise ValueError("주인 노드와 수취 노드는 서로 달라야 합니다.")
        with self._cond:
            if self._attempted:
                raise ValueError("지급을 시작한 뒤에는 기준값을 바꿀 수 없습니다.")
            self._baseline = (info["identity_pubkey"], points, funds)

    def hold(self, timeout: float = 15) -> bool:
        """Start the one payment of this case. True once its HTLC is in flight."""
        with self._cond:
            if self._attempted:
                return self._held_at is not None and self._decision is None
            if self._request is None or self._baseline is None:
                raise ValueError("인보이스와 기준값이 먼저 필요합니다.")
            # Set before anything can fail so no path ever sends a second time.
            self._attempted = True
        if self._audit is not None:
            self._audit("send", self.payment_hash)
        # LND's attempt timeout covers the whole hold window, not only the
        # wait for the first HTLC, so the payment is never failed while held.
        window = max(1, int(timeout)) + self.verify_seconds + int(self.settle_seconds)
        stream = self.lnd.send_payment(self._request, timeout_seconds=min(window, 600),
                                       read_seconds=window + 60)
        with self._cond:
            self._sent = True
            self._streaming = True
        threading.Thread(target=self._consume, args=(stream,), daemon=True,
                         name=f"nrk-pay-{self.payment_hash[:8]}").start()
        deadline = time.monotonic() + timeout
        with self._cond:
            while self._streaming and not self._in_flight() and self._outcome() is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(left)
        with self._cond:
            unseen = not self._in_flight() and self._outcome() is None
        if unseen:
            self._track()
        with self._cond:
            if self._in_flight():
                self._held_at = time.monotonic()
                self._status = "held"
                return True
            outcome = self._outcome()
            if outcome == "cancelled":
                # Nothing is locked; tell the helper to drop its open invoice.
                self._decision = "cancelled"
            self._status = outcome or "unknown"
            return False

    def _consume(self, stream):
        try:
            for update in stream:
                if update.get("payment_hash") == self.payment_hash:
                    with self._cond:
                        self._payment = update
                        self._cond.notify_all()
        except Exception as exc:  # the payment is re-read through TrackPaymentV2
            LOG.info("payment stream ended without a final update: %s", type(exc).__name__)
        finally:
            with self._cond:
                self._streaming = False
                self._cond.notify_all()

    def _track(self):
        try:
            update = self.lnd.track_payment(self.payment_hash)
        except (RPCError, ValueError) as exc:
            LOG.info("payment track failed: %s", exc)
            return
        if update.get("payment_hash") == self.payment_hash:
            with self._cond:
                self._payment = update
                self._cond.notify_all()

    def _in_flight(self):
        payment = self._payment
        if not payment or payment.get("status") != "IN_FLIGHT":
            return False
        expiries = [int(htlc["route"]["total_time_lock"]) for htlc in payment.get("htlcs", [])
                    if htlc.get("status") == "IN_FLIGHT"]
        if not expiries:
            return False
        self._expiry_height = min(expiries)
        return True

    def _outcome(self):
        status = (self._payment or {}).get("status")
        if status == "SUCCEEDED":
            return "paid"
        if status == "FAILED":
            return "cancelled"
        return None

    def _owner_check(self):
        identity, points, funds = self._baseline
        height = self.core.read("getblockchaininfo")["blocks"]
        info, current, _, balance, _ = _state(self.lnd)
        channels = self.lnd.read("ListChannels").get("channels", [])
        peers = {peer["pub_key"] for peer in self.lnd.read("ListPeers").get("peers", [])}
        target = any(ch["active"] and ch["remote_pubkey"] == self.receiver
                     and (self.channel_point is None or ch["channel_point"] == self.channel_point)
                     for ch in channels)
        with self._cond:
            held = self._in_flight()
            expiry = self._expiry_height
        return (target and self.receiver in peers and held
                and info["identity_pubkey"] == identity and points <= current
                and balance >= funds - self.sats
                and info["synced_to_chain"] and info["block_height"] == height
                and expiry - self.core.read("getblockchaininfo")["blocks"] > BLOCK_MARGIN)

    def finish(self, verified) -> str:
        """Release only after verified() and the owner check pass in time; else cancel."""
        with self._cond:
            if not self._attempted:
                raise ValueError("지급을 시작하지 않았습니다.")
            if self._status in {"paid", "cancelled"}:
                return self._status
            if not self._sent:
                self._decision = "cancelled"
                self._status = "cancelled"
                return "cancelled"
            decide = self._decision is None and not self._deciding
            if decide:
                self._deciding = True
            held_at = self._held_at
        if not decide:
            # Another caller is deciding; never decide twice, only wait and re-check.
            end = time.monotonic() + self.verify_seconds + 5
            with self._cond:
                while self._decision is None and time.monotonic() < end:
                    self._cond.wait(0.25)
                if self._decision is None:
                    return self._status
            return self._settled(self.settle_seconds)
        passed = False
        try:
            passed = held_at is not None and self._verify(verified, held_at + self.verify_seconds)
        finally:
            with self._cond:
                self._decision = "released" if passed else "cancelled"
                if passed:
                    self._status = "released"
                self._cond.notify_all()
        if self._audit is not None:
            self._audit("release" if passed else "cancel", self.payment_hash)
        return self._settled(self.settle_seconds)

    def _verify(self, verified, deadline):
        while time.monotonic() < deadline:
            try:
                if verified() and self._owner_check() and time.monotonic() <= deadline:
                    return True
            except Exception as exc:  # an unreadable check never releases the secret
                LOG.info("verification read failed: %s", type(exc).__name__)
            time.sleep(0.25)
        return False

    def _settled(self, seconds):
        deadline = time.monotonic() + seconds
        while True:
            with self._cond:
                outcome = self._outcome()
                if outcome is not None:
                    self._status = outcome
                    return outcome
                if self._streaming:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    self._cond.wait(min(left, 0.5))
                    continue
            if time.monotonic() >= deadline:
                break
            self._track()
            with self._cond:
                if self._outcome() is None:
                    self._cond.wait(0.25)
        with self._cond:
            outcome = self._outcome()
            self._status = outcome or "unknown"
            return self._status

    def cancel(self) -> str:
        """Decide 'cancelled' for a case that ended before hold(); nothing is ever sent."""
        with self._cond:
            if self._attempted:
                return self._status
            self._attempted = True
            self._decision = "cancelled"
            self._status = "cancelled"
            self._cond.notify_all()
        if self._audit is not None:
            self._audit("cancel", self.payment_hash)
        return "cancelled"

    def settlement(self) -> dict:
        with self._cond:
            if self._decision == "released":
                return {"state": "released", "preimage": self._preimage.hex()}
            if self._decision == "cancelled":
                return {"state": "cancelled"}
            return {"state": "pending"}


def helper_node(path):
    """The helper's own LND from a JSON file: url, cert, macaroon, info_macaroon.

    macaroon may carry only the hold-invoice calls (RECEIVER_PERMISSIONS);
    info_macaroon only GetInfo, for the regtest guard."""
    data = json.loads(Path(path).read_text())
    lnd = Lnd(data["url"], Path(data["cert"]), Path(data["info_macaroon"]), Path(data["macaroon"]))
    if not set(macaroon_permissions(lnd.admin_mac.read_bytes())) <= RECEIVER_PERMISSIONS:
        raise ValueError("돕는 사람 노드에는 인보이스 전용 매커룬만 지정하세요.")
    return lnd


def helper_invoice(lnd, terms: dict) -> str:
    """Create the hold invoice for the offer's hash on the helper's own node."""
    try:
        sats, digest = terms["sats"], terms["payment_hash"]
        verify, expires_at = terms["verify_seconds"], terms["expires_at"]
        criterion = terms["criterion"]
    except (KeyError, TypeError):
        raise ValueError("사건 조건이 완전하지 않습니다.") from None
    if (not _sats(sats) or not _verify_seconds(verify) or criterion != CRITERION
            or not isinstance(digest, str) or not _HEX32.fullmatch(digest)
            or type(expires_at) is not int):
        raise ValueError("사건 조건이 허용 범위를 벗어났습니다.")
    seconds = expires_at - int(time.time())
    if seconds < verify + MIN_INVOICE_SECONDS:
        raise ValueError("사건 조건이 곧 만료됩니다.")
    created = lnd.receiver("POST", "/v2/invoices/hodl", {
        "hash": _encoded(bytes.fromhex(digest)), "value": str(sats),
        "cltv_expiry": str(CLTV_DELTA), "expiry": str(min(seconds, 86_400)),
    })
    return created["payment_request"]


def helper_finish(lnd, payment_hash: str, settlement: dict) -> str:
    """Settle with a released preimage or cancel on cancelled; returns the state read back."""
    if not isinstance(payment_hash, str) or not _HEX32.fullmatch(payment_hash):
        raise ValueError("결제 해시 형식이 아닙니다.")
    path = f"/v1/invoice/{payment_hash}"
    state = settlement.get("state") if isinstance(settlement, dict) else None
    current = lnd.receiver("GET", path)["state"]
    if state == "released":
        preimage = settlement.get("preimage")
        if not isinstance(preimage, str) or not _HEX32.fullmatch(preimage):
            raise ValueError("공개된 비밀 형식이 아닙니다.")
        if hashlib.sha256(bytes.fromhex(preimage)).hexdigest() != payment_hash:
            raise ValueError("공개된 비밀이 결제 해시와 맞지 않습니다.")
        if current == "ACCEPTED":
            try:
                lnd.receiver("POST", "/v2/invoices/settle",
                             {"preimage": _encoded(bytes.fromhex(preimage))})
            except RPCError:
                if lnd.receiver("GET", path)["state"] != "SETTLED":
                    raise
    elif state == "cancelled":
        if current in {"OPEN", "ACCEPTED"}:
            try:
                lnd.receiver("POST", "/v2/invoices/cancel",
                             {"payment_hash": _encoded(bytes.fromhex(payment_hash))})
            except RPCError:
                if lnd.receiver("GET", path)["state"] != "CANCELED":
                    raise
    elif state != "pending":
        raise ValueError("정산 상태를 알 수 없습니다.")
    return lnd.receiver("GET", path)["state"]
