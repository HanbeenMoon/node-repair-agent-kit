"""Paid case where neither side holds the other's node credential."""
import hashlib
import json
import logging
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from nrk.payment import _state
from nrk.permissions import PAYER_PERMISSIONS, RECEIVER_PERMISSIONS, macaroon_permissions
from nrk.rpc import Lnd, RPCError
from nrk.settlement import CRITERION, Offer, helper_finish, helper_invoice

LOG = logging.getLogger("nrk.e2e")
RECEIVER = "02" + "b" * 64
OWNER = "03" + "a" * 64


# ---------------------------------------------------------------- unit fakes

class FakeCore:
    def read(self, method):
        assert method == "getblockchaininfo"
        return {"chain": "regtest", "blocks": 100}


class FakeLnd:
    """The owner's own LND. The payment stream is driven by the test."""

    def __init__(self):
        self.decoded = None
        self.sent = 0
        self.updates = queue.Queue()
        self.tracked = None

    def require_regtest(self):
        return None

    def decode_invoice(self, payment_request):
        if payment_request == "lnbcrtgarbage000":
            raise RPCError("DecodePayReq", 500)
        return dict(self.decoded)

    def send_payment(self, payment_request, *, timeout_seconds, read_seconds):
        self.sent += 1

        def stream():
            while True:
                try:
                    item = self.updates.get(timeout=5)
                except queue.Empty:
                    return
                if item is None:
                    return
                yield item
        return stream()

    def track_payment(self, payment_hash):
        if self.tracked is None:
            raise RPCError("TrackPaymentV2", 404)
        return self.tracked

    def read(self, name, *, helper=False):
        return {
            "GetInfo": {"identity_pubkey": OWNER, "synced_to_chain": True, "block_height": 100},
            "ListChannels": {"channels": [{
                "channel_point": "c" * 64 + ":0", "active": True, "remote_pubkey": RECEIVER,
                "local_balance": "399000", "commit_fee": "2000", "initiator": True}]},
            "PendingChannels": {"total_limbo_balance": "0", "pending_open_channels": []},
            "WalletBalance": {"total_balance": "500000"},
            "ListPeers": {"peers": [{"pub_key": RECEIVER}]},
        }[name]


def _decoded(offer, **changes):
    return {"payment_hash": offer.payment_hash, "num_satoshis": str(offer.sats),
            "num_msat": str(offer.sats * 1000), "destination": RECEIVER,
            "timestamp": str(int(time.time())), "expiry": "600", "cltv_expiry": "80", **changes}


def _update(offer, status, htlc="IN_FLIGHT"):
    return {"payment_hash": offer.payment_hash, "status": status, "value_sat": str(offer.sats),
            "fee_sat": "0", "htlcs": [{"status": htlc, "route": {"total_time_lock": "180"}}]}


def _offer(lnd, **kwargs):
    offer = Offer(lnd, FakeCore(), sats=kwargs.pop("sats", 1000),
                  verify_seconds=kwargs.pop("verify_seconds", 2), receiver=RECEIVER, **kwargs)
    lnd.decoded = _decoded(offer)
    return offer


def test_terms_carry_only_the_hash():
    lnd = FakeLnd()
    offer = _offer(lnd)
    terms = offer.terms()
    assert terms["payment_hash"] == offer.payment_hash and terms["criterion"] == CRITERION
    assert set(terms) == {"sats", "payment_hash", "criterion", "verify_seconds", "expires_at"}
    assert offer._preimage.hex() not in json.dumps(terms) + repr(offer)
    assert offer.settlement() == {"state": "pending"}
    with pytest.raises(ValueError):
        Offer(lnd, FakeCore(), sats=0, verify_seconds=2, receiver=RECEIVER)
    with pytest.raises(ValueError):
        Offer(lnd, FakeCore(), sats=1000, verify_seconds=61, receiver=RECEIVER)
    with pytest.raises(ValueError):
        Offer(lnd, FakeCore(), sats=1000, verify_seconds=2, receiver="not-a-key")


@pytest.mark.parametrize("changes", [
    {"payment_hash": "0" * 64},
    {"num_satoshis": "1001", "num_msat": "1001000"},
    {"num_msat": "1000001"},
    {"destination": "02" + "c" * 64},
    {"timestamp": str(int(time.time()) - 600)},
    {"expiry": "30"},
    {"cltv_expiry": "19"},
    {"cltv_expiry": "1000"},
    {"cltv_expiry": None},
])
def test_attach_refuses_mismatch_and_changes_nothing(changes):
    lnd = FakeLnd()
    offer = _offer(lnd)
    lnd.decoded = _decoded(offer, **changes)
    with pytest.raises(ValueError):
        offer.attach("lnbcrt10u1fake000")
    assert offer.status == "none"
    lnd.decoded = _decoded(offer)
    offer.attach("lnbcrt10u1fake000")
    assert offer.status == "invoice"


def test_one_invoice_per_offer():
    lnd = FakeLnd()
    offer = _offer(lnd)
    with pytest.raises(ValueError):
        offer.attach("lnbcrtgarbage000")
    assert offer.status == "none"
    offer.attach("lnbcrt10u1first000")
    with pytest.raises(ValueError):
        offer.attach("lnbcrt10u1second00")
    assert offer.status == "invoice" and offer._request == "lnbcrt10u1first000"


def test_hold_needs_invoice_and_baseline():
    lnd = FakeLnd()
    offer = _offer(lnd)
    with pytest.raises(ValueError):
        offer.hold(0.1)
    offer.attach("lnbcrt10u1fake000")
    with pytest.raises(ValueError):
        offer.hold(0.1)
    with pytest.raises(ValueError):
        offer.finish(lambda: True)
    assert lnd.sent == 0


def test_hold_sends_once_even_when_called_twice_or_concurrently():
    lnd = FakeLnd()
    events = []
    offer = _offer(lnd, audit=lambda event, digest: events.append((event, digest, lnd.sent)))
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    lnd.updates.put(_update(offer, "IN_FLIGHT"))
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: offer.hold(1), range(4)))
    assert lnd.sent == 1
    assert results.count(True) >= 1 and offer.status == "held"
    # The hash is noted before the payment starts (SPEC P4).
    assert events == [("send", offer.payment_hash, 0)]
    assert offer.hold(1) is True and lnd.sent == 1
    lnd.updates.put(None)


def test_failed_payment_is_never_retried():
    lnd = FakeLnd()
    offer = _offer(lnd)
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    lnd.updates.put(_update(offer, "FAILED", htlc="FAILED"))
    assert offer.hold(1) is False
    assert offer.status == "cancelled" and offer.settlement() == {"state": "cancelled"}
    assert offer.hold(1) is False and lnd.sent == 1
    assert offer.finish(lambda: True) == "cancelled"
    assert lnd.sent == 1 and "preimage" not in offer.settlement()


def test_audit_failure_sends_nothing_ever():
    lnd = FakeLnd()

    def audit(event, digest):
        raise OSError("disk full")

    offer = _offer(lnd, audit=audit)
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    with pytest.raises(OSError):
        offer.hold(0.1)
    assert offer.hold(0.1) is False
    assert offer.finish(lambda: True) == "cancelled"
    assert lnd.sent == 0 and offer.settlement() == {"state": "cancelled"}


def test_not_verified_cancels_without_preimage():
    lnd = FakeLnd()
    offer = _offer(lnd, verify_seconds=1, settle_seconds=5)
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    lnd.updates.put(_update(offer, "IN_FLIGHT"))
    assert offer.hold(1)
    assert offer.settlement() == {"state": "pending"}

    def helper_cancels():
        while offer.settlement()["state"] == "pending":
            time.sleep(0.05)
        lnd.updates.put(_update(offer, "FAILED", htlc="FAILED"))

    worker = threading.Thread(target=helper_cancels)
    worker.start()
    assert offer.finish(lambda: False) == "cancelled"
    worker.join(5)
    assert offer.settlement() == {"state": "cancelled"}
    assert offer.status == "cancelled" and lnd.sent == 1


def test_owner_check_blocks_release_when_funds_drop():
    lnd = FakeLnd()
    offer = _offer(lnd, verify_seconds=1, settle_seconds=0.3)
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    lnd.updates.put(_update(offer, "IN_FLIGHT"))
    assert offer.hold(1)
    original = lnd.read

    def poorer(name, *, helper=False):
        data = original(name)
        if name == "WalletBalance":
            return {"total_balance": "498999"}  # baseline - sats - 1
        return data

    lnd.read = poorer
    assert offer.finish(lambda: True) == "unknown"
    assert offer.settlement() == {"state": "cancelled"}


def test_release_without_settle_stays_unknown_and_rechecks_same_payment():
    lnd = FakeLnd()
    offer = _offer(lnd, verify_seconds=2, settle_seconds=0.3)
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    lnd.updates.put(_update(offer, "IN_FLIGHT"))
    assert offer.hold(1)
    checks = []
    assert offer.finish(lambda: checks.append(1) or True) == "unknown"
    settlement = offer.settlement()
    assert settlement["state"] == "released"
    assert hashlib.sha256(bytes.fromhex(settlement["preimage"])).hexdigest() == offer.payment_hash
    assert offer.status == "unknown"
    assert offer.hold(1) is False and lnd.sent == 1
    # The stream ends; a later call reads the same payment through TrackPaymentV2.
    lnd.updates.put(None)
    lnd.tracked = _update(offer, "SUCCEEDED", htlc="SUCCEEDED")
    before = len(checks)
    assert offer.finish(lambda: checks.append(1) or True) == "paid"
    assert len(checks) == before and lnd.sent == 1


def test_concurrent_finish_decides_once_and_a_crashing_check_never_releases():
    lnd = FakeLnd()
    events = []
    offer = _offer(lnd, verify_seconds=1, settle_seconds=0.3,
                   audit=lambda event, digest: events.append(event))
    offer.attach("lnbcrt10u1fake000")
    offer.baseline()
    lnd.updates.put(_update(offer, "IN_FLIGHT"))
    assert offer.hold(1)

    def broken():
        raise RuntimeError("check crashed")

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: offer.finish(broken), range(2)))
    assert results == ["unknown", "unknown"]
    assert offer.settlement() == {"state": "cancelled"}
    assert events == ["send", "cancel"] and lnd.sent == 1
    lnd.updates.put(None)


class FakeReceiver:
    def __init__(self, state):
        self.state = state
        self.calls = []

    def receiver(self, method, path, body=None):
        self.calls.append((method, path))
        if path == "/v2/invoices/settle":
            self.state = "SETTLED"
        elif path == "/v2/invoices/cancel":
            self.state = "CANCELED"
        elif path == "/v2/invoices/hodl":
            return {"payment_request": "lnbcrt10u1helper00"}
        return {"state": self.state}


def test_helper_side_checks_preimage_and_terms():
    lnd = FakeLnd()
    offer = _offer(lnd)
    helper = FakeReceiver("ACCEPTED")
    assert helper_invoice(helper, offer.terms()) == "lnbcrt10u1helper00"
    with pytest.raises(ValueError):
        helper_invoice(helper, {**offer.terms(), "criterion": "other"})
    with pytest.raises(ValueError):
        helper_invoice(helper, {**offer.terms(), "expires_at": int(time.time())})
    assert helper_finish(helper, offer.payment_hash, {"state": "pending"}) == "ACCEPTED"
    with pytest.raises(ValueError):
        helper_finish(helper, offer.payment_hash, {"state": "released", "preimage": "1" * 64})
    assert ("POST", "/v2/invoices/settle") not in helper.calls
    assert helper_finish(helper, offer.payment_hash,
                         {"state": "released", "preimage": offer._preimage.hex()}) == "SETTLED"
    assert helper_finish(FakeReceiver("ACCEPTED"), offer.payment_hash,
                         {"state": "cancelled"}) == "CANCELED"


def test_permission_sets_are_disjoint_and_narrow():
    assert not PAYER_PERMISSIONS & RECEIVER_PERMISSIONS
    names = {action for _, action in PAYER_PERMISSIONS | RECEIVER_PERMISSIONS}
    assert not any(word in name for name in names
                   for word in ("SendCoins", "CloseChannel", "ListInvoices", "ListPayments",
                                "BakeMacaroon", "/lnrpc.Lightning/AddInvoice"))


# ---------------------------------------------------------------- regtest e2e

def _bake(lnd, path, permissions):
    from nrk.demo.lab import command

    command([lnd.lncli, f"--rpcserver={lnd.grpc}", "--network=regtest",
             f"--tlscertpath={lnd.cert}", f"--macaroonpath={lnd.admin_mac}", "bakemacaroon",
             f"--save_to={path}", *(f"{entity}:{action}" for entity, action in sorted(permissions))])
    path.chmod(0o600)
    return path


@pytest.fixture(scope="module")
def regtest():
    from nrk.demo.lab import lab

    with lab() as (root, btc, a, b, cli_a, address, core):
        # Owner: the lab's read macaroon plus a payer-only macaroon. No invoice rights.
        owner = replace(a, admin_mac=_bake(a, root / "payer.macaroon", PAYER_PERMISSIONS))
        # Helper: GetInfo for the network guard plus hold-invoice rights on its own node.
        helper = replace(
            b, read_mac=_bake(b, root / "helper-read.macaroon", {("uri", "/lnrpc.Lightning/GetInfo")}),
            admin_mac=_bake(b, root / "helper-invoice.macaroon", RECEIVER_PERMISSIONS))
        assert set(macaroon_permissions(owner.admin_mac.read_bytes())) == PAYER_PERMISSIONS
        assert set(macaroon_permissions(helper.admin_mac.read_bytes())) == RECEIVER_PERMISSIONS
        yield {"owner": owner, "helper": helper, "core": core, "cli_a": cli_a,
               "receiver": address.split("@")[0], "a_url": a.url, "b_url": b.url}


@pytest.fixture
def calls(monkeypatch):
    """Record every LND REST call by node URL and credential file."""
    seen = []
    request, stream = Lnd._request, Lnd._stream

    def spy_request(self, method, path, mac, **kwargs):
        seen.append((self.url, path, hashlib.sha256(mac).hexdigest()))
        return request(self, method, path, mac, **kwargs)

    def spy_stream(self, method, path, mac, *args):
        seen.append((self.url, path, hashlib.sha256(mac).hexdigest()))
        return stream(self, method, path, mac, *args)

    monkeypatch.setattr(Lnd, "_request", spy_request)
    monkeypatch.setattr(Lnd, "_stream", spy_stream)
    return seen


def _payments(cli_a, digest):
    payments = json.loads(cli_a("listpayments", "--include_incomplete"))["payments"]
    return [payment for payment in payments if payment["payment_hash"] == digest]


def _invoice(helper, digest):
    return helper.receiver("GET", f"/v1/invoice/{digest}")["state"]


def _accepted(helper, offer):
    # The owner sees its HTLC in flight before the helper's node has accepted it.
    deadline = time.monotonic() + 10
    while _invoice(helper, offer.payment_hash) != "ACCEPTED":
        assert time.monotonic() < deadline, "helper invoice was not accepted"
        time.sleep(0.1)


def _macs(lnd):
    return {hashlib.sha256(lnd.read_mac.read_bytes()).hexdigest(),
            hashlib.sha256(lnd.admin_mac.read_bytes()).hexdigest()}


def _release_when_decided(offer, helper):
    deadline = time.monotonic() + 70
    while offer.settlement()["state"] == "pending":
        assert time.monotonic() < deadline, "owner never decided"
        time.sleep(0.1)
    settlement = offer.settlement()
    return settlement, helper_finish(helper, offer.payment_hash, settlement)


@pytest.mark.e2e
def test_tampered_invoices_refused_before_any_payment(regtest):
    owner, helper, core, cli_a = (regtest[k] for k in ("owner", "helper", "core", "cli_a"))
    offer = Offer(owner, core, sats=1000, verify_seconds=10, receiver=regtest["receiver"])
    offer.baseline()
    other = Offer(owner, core, sats=1000, verify_seconds=10, receiver=regtest["receiver"])
    tampered = {
        "wrong amount": helper_invoice(helper, {**offer.terms(), "sats": 1001}),
        "wrong hash": helper_invoice(helper, other.terms()),
        # Same hash and amount, but issued by a node that is not the registered peer.
        "other destination": json.loads(cli_a("addholdinvoice", offer.payment_hash,
                                              "--amt", "1000"))["payment_request"],
    }
    for label, request in tampered.items():
        with pytest.raises(ValueError):
            offer.attach(request)
        assert offer.status == "none", label
    with pytest.raises(ValueError):
        offer.hold()
    assert not _payments(cli_a, offer.payment_hash) and not _payments(cli_a, other.payment_hash)
    for digest in (offer.payment_hash, other.payment_hash):
        assert helper_finish(helper, digest, {"state": "cancelled"}) == "CANCELED"
    cli_a("cancelinvoice", offer.payment_hash)
    LOG.info("wrong amount, wrong hash and other destination refused; no payment sent")


@pytest.mark.e2e
def test_credentials_stay_on_their_own_side(regtest):
    owner, helper = regtest["owner"], regtest["helper"]
    offer = Offer(owner, regtest["core"], sats=1000, verify_seconds=10, receiver=regtest["receiver"])
    request = helper_invoice(helper, offer.terms())
    # The helper's invoice credential cannot pay; the owner's payer credential cannot invoice.
    with pytest.raises(RPCError) as paying:
        list(helper.send_payment(request, timeout_seconds=5, read_seconds=10))
    with pytest.raises(RPCError) as invoicing:
        owner.receiver("POST", "/v2/invoices/hodl", {
            "hash": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=", "value": "1000"})
    # Both are LND's own HTTP refusals, not local guards.
    assert paying.value.status is not None and invoicing.value.status is not None
    assert helper_finish(helper, offer.payment_hash, {"state": "cancelled"}) == "CANCELED"
    LOG.info("LND refused payment with the helper credential and invoicing with the payer credential")


@pytest.mark.e2e
def test_paid_when_verified(regtest, calls):
    owner, helper, core, cli_a = (regtest[k] for k in ("owner", "helper", "core", "cli_a"))
    events = []
    offer = Offer(owner, core, sats=1000, verify_seconds=10, receiver=regtest["receiver"],
                  audit=lambda event, digest: events.append((event, digest)), settle_seconds=30)
    offer.baseline()
    offer.attach(helper_invoice(helper, offer.terms()))
    assert offer.hold()
    _accepted(helper, offer)
    assert offer.settlement() == {"state": "pending"}
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(offer.finish, lambda: True)
        settlement, helper_state = _release_when_decided(offer, helper)
        assert settlement["state"] == "released" and helper_state == "SETTLED"
        assert result.result(timeout=60) == "paid"
    assert offer.status == "paid" and _invoice(helper, offer.payment_hash) == "SETTLED"
    [payment] = _payments(cli_a, offer.payment_hash)
    assert payment["status"] == "SUCCEEDED"
    assert int(payment["value_sat"]) == 1000 and int(payment["fee_sat"]) == 0
    assert payment["payment_preimage"] == settlement["preimage"]
    assert events == [("send", offer.payment_hash), ("release", offer.payment_hash)]
    owner_macs, helper_macs = _macs(owner), _macs(helper)
    for url, path, mac in calls:
        assert (url, mac in owner_macs, mac in helper_macs) in {
            (regtest["a_url"], True, False), (regtest["b_url"], False, True)}, path
    LOG.info("verified case paid: helper SETTLED, owner payment SUCCEEDED, 1000 sat, fee 0")


@pytest.mark.e2e
def test_cancelled_when_not_verified(regtest):
    owner, helper, core = regtest["owner"], regtest["helper"], regtest["core"]
    funds = _state(owner)[3]
    offer = Offer(owner, core, sats=1000, verify_seconds=3, receiver=regtest["receiver"],
                  settle_seconds=30)
    offer.baseline()
    offer.attach(helper_invoice(helper, offer.terms()))
    assert offer.hold()
    _accepted(helper, offer)
    assert _state(owner)[3] == funds - 1000
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(offer.finish, lambda: False)
        settlement, helper_state = _release_when_decided(offer, helper)
        assert settlement == {"state": "cancelled"} and helper_state == "CANCELED"
        assert result.result(timeout=60) == "cancelled"
    assert "preimage" not in offer.settlement()
    [payment] = _payments(regtest["cli_a"], offer.payment_hash)
    assert payment["status"] == "FAILED"
    deadline = time.monotonic() + 20
    while _state(owner)[3] != funds:
        assert time.monotonic() < deadline, "owner funds did not return to baseline"
        time.sleep(0.25)
    LOG.info("unverified case cancelled: helper CANCELED, owner funds back to baseline")


@pytest.mark.e2e
def test_unknown_when_helper_never_settles(regtest, monkeypatch):
    owner, helper, core, cli_a = (regtest[k] for k in ("owner", "helper", "core", "cli_a"))
    sends = []
    send = Lnd.send_payment

    def counted(self, *args, **kwargs):
        sends.append(self.url)
        # End the update stream early so later checks go through TrackPaymentV2.
        return send(self, *args, **{**kwargs, "read_seconds": 2})

    monkeypatch.setattr(Lnd, "send_payment", counted)
    offer = Offer(owner, core, sats=1000, verify_seconds=10, receiver=regtest["receiver"],
                  settle_seconds=3)
    offer.baseline()
    offer.attach(helper_invoice(helper, offer.terms()))
    assert offer.hold()
    _accepted(helper, offer)
    assert offer.finish(lambda: True) == "unknown"
    assert offer.settlement()["state"] == "released" and offer.status == "unknown"
    assert _invoice(helper, offer.payment_hash) == "ACCEPTED"
    assert offer.hold() is False and sends == [owner.url]
    # A late settle is picked up by re-checking the same payment, without verifying again.
    assert helper_finish(helper, offer.payment_hash, offer.settlement()) == "SETTLED"
    checks = []
    assert offer.finish(lambda: checks.append(1) or True) == "paid"
    assert checks == [] and sends == [owner.url]
    [payment] = _payments(cli_a, offer.payment_hash)
    assert payment["status"] == "SUCCEEDED" and len(payment["htlcs"]) == 1
    assert owner.track_payment(offer.payment_hash)["status"] == "SUCCEEDED"
    LOG.info("released but unsettled stayed unknown; no second payment; late settle read as paid")
