"""LND identifier decoder adapted from kkureomi (MIT)."""

def macaroon_permissions(raw: bytes) -> list[tuple[str, str]]:
    """Decode (entity, action) pairs from an LND macaroon (v2 binary + MacaroonId protobuf). Raises on anything odd."""
    def varint(b, i):
        n = shift = 0
        while True:
            c = b[i]; i += 1
            n |= (c & 0x7F) << shift
            if not c & 0x80:
                return n, i
            shift += 7

    def fields(b):
        i = 0
        while i < len(b):
            key, i = varint(b, i)
            wt = key & 7
            if wt == 0:
                v, i = varint(b, i)
            elif wt == 2:
                ln, i = varint(b, i); v = b[i:i + ln]; i += ln
            else:
                raise ValueError("unexpected wire type")
            yield key >> 3, v

    if not raw or raw[0] != 2:
        raise ValueError("not a v2 macaroon")
    i, ident = 1, None
    while i < len(raw):
        ft = raw[i]; i += 1
        if ft == 0:
            break
        ln, i = varint(raw, i)
        data = raw[i:i + ln]; i += ln
        if ft == 2 and ident is None:
            ident = data
    if not ident or ident[0] != 3:
        raise ValueError("no LND macaroon id")
    perms = []
    for f, v in fields(ident[1:]):
        if f == 3:  # Op{entity=1, actions=2*}
            ent, acts = "", []
            for g, w in fields(v):
                if g == 1:
                    ent = w.decode()
                elif g == 2:
                    acts.append(w.decode())
            perms += [(ent, a) for a in acts]
    if not perms:
        raise ValueError("macaroon carries no permissions")
    return perms


READS = {
    "GetInfo": "/v1/getinfo",
    "ListChannels": "/v1/channels",
    "PendingChannels": "/v1/channels/pending",
    "ListPeers": "/v1/peers",
    "WalletBalance": "/v1/balance/blockchain",
}
HELPER_READS = ("GetInfo", "ListChannels", "PendingChannels")
# Paid case without shared credentials (nrk/settlement.py). The owner's executor
# macaroon needs PAYER_PERMISSIONS on top of its repair grants; the helper bakes
# RECEIVER_PERMISSIONS on its own node. Neither set can move funds on-chain,
# open or close channels, or read other invoices or payments in bulk.
PAYER_PERMISSIONS = frozenset({
    ("uri", "/lnrpc.Lightning/DecodePayReq"),
    ("uri", "/routerrpc.Router/SendPaymentV2"),
    ("uri", "/routerrpc.Router/TrackPaymentV2"),
})
RECEIVER_PERMISSIONS = frozenset({
    ("uri", "/invoicesrpc.Invoices/AddHoldInvoice"),
    ("uri", "/invoicesrpc.Invoices/SettleInvoice"),
    ("uri", "/invoicesrpc.Invoices/CancelInvoice"),
    ("uri", "/lnrpc.Lightning/LookupInvoice"),
})
READ_ENTITIES = {"info", "offchain", "onchain", "peers"}


def assert_read_only(raw: bytes, *, helper: bool = False) -> None:
    allowed = {("uri", "/lnrpc.Lightning/" + name)
               for name in (HELPER_READS if helper else READS)}
    if not helper:
        allowed |= {(entity, "read") for entity in READ_ENTITIES}
    try:
        permissions = set(macaroon_permissions(raw))
    except (ValueError, IndexError, TypeError, OverflowError):
        raise ValueError("매커룬 권한을 해석할 수 없습니다.") from None
    if not permissions <= allowed:
        raise ValueError("허용된 읽기 전용 매커룬이 필요합니다.")
