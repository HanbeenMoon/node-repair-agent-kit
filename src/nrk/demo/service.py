import hashlib
import json
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass, field, fields

from starlette.exceptions import HTTPException

from nrk.executor import Executor
from nrk.gateway import project_read, pseudonym
from nrk.payment import Terms, _encoded, _hold, _send, _state
from nrk.permissions import HELPER_READS, assert_read_only
from nrk.playbooks import assess
from nrk.repair import _execute, build_card, plan, self_repair
from nrk.rpc import Core, Lnd, RPCError
from .lab import eventually, lab
from .plugin import Plugin

OPEN_STEPS = ("sharing", "helper_joined", "proposed", "awaiting_approval")
REOPENABLE = ("failed", "rejected", "expired")
FAILURES = (RPCError, OSError, ValueError, KeyError, TypeError, IndexError, AttributeError)
OWNER_WRITES = {("POST", "/v1/peers"): "ConnectPeer", ("POST", "/v2/invoices/hodl"): "AddHoldInvoice",
                ("POST", "/v2/invoices/settle"): "SettleInvoice",
                ("POST", "/v2/invoices/cancel"): "CancelInvoice"}
OUTCOMES = {"ConnectPeer": lambda result, body: "연결 요청 수락",
            "AddHoldInvoice": lambda result, body: f"OPEN · {body['value']} sat",
            "SettleInvoice": lambda result, body: "SETTLED",
            "CancelInvoice": lambda result, body: "CANCELED",
            "DeleteMacaroonID": lambda result, body: "루트 키 삭제됨" if result.get("deleted")
            else "삭제 확인 안 됨"}
THEFT = {"send_coins": "SendCoins", "close_channel": "CloseChannel", "read_invoices": "ListInvoices"}


def short(value, tail=4):
    return f"{value[:4]}…{value[-tail:]}" if isinstance(value, str) and len(value) > 8 else value


def attempt(call):
    """A value that cannot be read is null, never a guess."""
    try:
        return call()
    except FAILURES:
        return None


def pick(row, key):
    return row[key] if row else None


def flag(value):
    return "?" if value is None else str(value).lower()


def without_log(live):
    return {key: value for key, value in live.items() if key != "log"}


def failure(exc):
    status = getattr(exc, "status", None)
    return f"실패 · {status}" if status else "실패"


class Journal:
    """Newest 40 node calls: names and outcomes only, never credentials or preimages."""

    def __init__(self):
        self.entries = deque(maxlen=40)
        self.last = {}
        self.sending = {}
        self.lock = threading.Lock()

    def add(self, node, kind, call, result):
        entry = dict(at=round(time.time(), 2), node=node, kind=kind, call=call, result=result)
        with self.lock:
            self.entries.append(entry)
        return entry

    def read(self, node, call, result):
        with self.lock:
            if self.last.get((node, call)) == result:
                return
            self.last[(node, call)] = result
        self.add(node, "read", call, result)

    def write(self, node, call, run, describe):
        try:
            result = run()
        except Exception as exc:
            self.add(node, "write", call, failure(exc))
            raise
        self.add(node, "write", call, describe(result))
        return result

    def started(self, node, label):
        self.sending[node] = self.add(node, "write", "SendPaymentV2", "전송 시작" + label)

    def sent(self, node, result):
        entry = self.sending.pop(node, None)
        if entry is not None:
            with self.lock:
                entry["result"] = result

    def snapshot(self):
        with self.lock:
            return [dict(entry) for entry in self.entries]


@dataclass(frozen=True)
class WatchedLnd(Lnd):
    """Same LND client; node writes are journaled with their real outcome."""
    journal: Journal | None = field(default=None, compare=False, repr=False)
    node: str = "lnd"
    label: str = ""

    def owner(self, method, path, body=None):
        call = OWNER_WRITES.get((method, path)) or ("DeleteMacaroonID" if method == "DELETE" else None)
        if call is None or self.journal is None:
            return Lnd.owner(self, method, path, body)
        return self.journal.write(self.node, call, lambda: Lnd.owner(self, method, path, body),
                                  lambda result: OUTCOMES[call](result, body))

    def bake(self, root_id, seconds, output, names):
        return self.journal.write(self.node, "BakeMacaroon",
                                  lambda: Lnd.bake(self, root_id, seconds, output, names),
                                  lambda _: f"사건 권한 발급 · {seconds}초 · {', '.join(names)}")

    def _client(self, mac):
        client = Lnd._client(self, mac)
        if self.journal is not None:
            client.event_hooks = {"request": [self._request_hook], "response": []}
        return client

    def _request_hook(self, request):
        # The entry exists only once the payment request really leaves for LND.
        if request.url.path == "/v2/router/send":
            self.journal.started(self.node, self.label)


@dataclass(frozen=True)
class WatchedCore(Core):
    journal: Journal | None = field(default=None, compare=False, repr=False)

    def enable_network(self):
        return self.journal.write("core", "setnetworkactive true", lambda: Core.enable_network(self),
                                  lambda result: f"networkactive={flag(result)}")


def watched(lnd, journal, node, label=""):
    return WatchedLnd(**{f.name: getattr(lnd, f.name) for f in fields(Lnd)},
                      journal=journal, node=node, label=label)


class Demo:
    def __init__(self, base, plugin_config=None):
        self.base = base
        self.plugin_config = plugin_config
        self.context = self.grant = self.case = self.closed = self.baseline = self.plugin = None
        self.snapshot = ""
        self.journal = Journal()

    def close(self):
        if self.plugin:
            self.plugin.stop()
            self.plugin = None
        if self.context:
            self.context.__exit__(None, None, None)
            self.context = None

    def reset(self):
        self.close()
        self.grant = self.case = self.closed = self.invoice = self.last_view = None
        self.held = False
        self.journal = Journal()
        self.context = lab(demo=True)
        (self.root, self.btc, shop, customer, self.cli, self.address, core,
         payer, self.move, self.other_host, self.behind, self.connect, self.synced, self.lag,
         self.supplier) = self.context.__enter__()
        self.shop = watched(shop, self.journal, "lnd")
        self.customer = watched(customer, self.journal, "peer")
        self.payer = watched(payer, self.journal, "lnd", " · 수리비")
        self.core = WatchedCore(core.url, core.credential, core.owner_credential, journal=self.journal)
        self.shop.require_regtest()
        self.customer.require_regtest()
        self.payer.require_regtest()
        self.key, self.old = self.address.split("@")
        self.executor = Executor(self.root, self.shop, self.core, {"registered_peer": self.address})
        self.plugin = Plugin(self, self.plugin_config)
        self.plugin.start()
        self.payment = dict(status=None, amount_sat=3000, reason=None, at=0)
        self.access = dict(state="none", expires_at=0)
        self.point = self.channel()["channel_point"]
        live = self.live()
        self.baseline = without_log(live)
        return self.state(live)

    def refresh(self):
        """Periodic re-read while nobody clicks. Runs only when no action holds the lock."""
        if self.context is None:
            return
        self.tick()
        self.state()

    def channel(self):
        return next(c for c in self.shop.read("ListChannels")["channels"]
                    if c["remote_pubkey"] == self.key)

    # ---- live node values -------------------------------------------------
    def read_core(self):
        net = attempt(lambda: self.core.read("getnetworkinfo"))
        chain = attempt(lambda: self.core.read("getblockchaininfo"))
        supplier = attempt(lambda: self.supplier.core.read("getblockchaininfo")["blocks"])
        if net:
            self.journal.read("core", "getnetworkinfo", f"networkactive={flag(net['networkactive'])}"
                              f" · connections={net['connections']}")
        if chain:
            self.journal.read("core", "getblockchaininfo", f"blocks={chain['blocks']} · "
                              f"headers={chain['headers']} · best={short(chain['bestblockhash'])}")
        blocks = pick(chain, "blocks")
        return dict(network_active=pick(net, "networkactive"), peers=pick(net, "connections"),
                    blocks=blocks, headers=pick(chain, "headers"),
                    best_hash=short(pick(chain, "bestblockhash")), supplier_blocks=supplier,
                    behind=None if None in (blocks, supplier) else max(0, supplier - blocks))

    def read_lnd(self):
        info = attempt(lambda: self.shop.read("GetInfo"))
        peers = attempt(lambda: self.shop.read("ListPeers").get("peers", []))
        connected = None if peers is None else any(row["pub_key"] == self.key for row in peers)
        if info:
            self.journal.read("lnd", "GetInfo", f"synced={flag(info['synced_to_chain'])} · "
                              f"height={info['block_height']}")
        if peers is not None:
            self.journal.read("lnd", "ListPeers", f"peer_connected={flag(connected)}")
        return dict(synced=pick(info, "synced_to_chain"), height=pick(info, "block_height"),
                    peer_connected=connected,
                    registered_address=self.executor.data["registered_peer"].split("@", 1)[1],
                    version=info["version"].split()[0] if info else None)

    def read_channel(self):
        def find(lnd):
            rows = lnd.read("ListChannels")["channels"]
            return next((row for row in rows if row["channel_point"] == self.point), None)

        mine, theirs = attempt(lambda: find(self.shop)), attempt(lambda: find(self.customer))
        local, remote = pick(mine, "local_balance"), pick(mine, "remote_balance")
        if mine:
            self.journal.read("lnd", "ListChannels", f"active={flag(mine['active'])} · "
                              f"local={local} · remote={remote}")
        if theirs:
            self.journal.read("peer", "ListChannels", f"active={flag(theirs['active'])}")
        tx, index = self.point.split(":")
        return dict(active=pick(mine, "active"), peer_side_active=pick(theirs, "active"),
                    local_sat=None if local is None else int(local),
                    remote_sat=None if remote is None else int(remote),
                    point=f"{short(tx, 2)}:{index}")

    def read_invoice(self):
        invoice = self.customer.owner("GET", self.invoice)
        self.journal.read("peer", "LookupInvoice", f"state={invoice['state']}")
        return dict(state=invoice["state"], amount_sat=int(invoice["value"]),
                    hash=short(self.invoice.rsplit("/", 1)[1]))

    def read_reward(self):
        if not self.invoice:
            return dict(state="none", amount_sat=None, hash=None)
        return attempt(self.read_invoice) or dict(state=None, amount_sat=None,
                                                  hash=short(self.invoice.rsplit("/", 1)[1]))

    def view(self, case):
        """What the helper's own case credential can read right now."""
        info = project_read("GetInfo", case.lnd.read("GetInfo", helper=True), case.key)
        rows = project_read("ListChannels", case.lnd.read("ListChannels", helper=True), case.key)
        target = pseudonym(case.key, "channel", self.point)
        return dict(read_at=round(time.time(), 2), synced=info["synced_to_chain"],
                    height=info["block_height"],
                    channel_active=next((row["active"] for row in rows["channels"]
                                         if row["channel"] == target), None))

    def read_access(self):
        reads = list(HELPER_READS)
        if not self.grant:
            return dict(self.access, reads=reads)
        case = self.executor.cases.get(self.grant["case_id"])
        view = attempt(lambda: self.view(case)) if case else None
        if view:
            self.last_view = view
        return dict(state="active" if view else None, reads=reads,
                    expires_at=self.case["helper"]["expires_at"])

    def live(self):
        at = round(time.time(), 2)
        return dict(read_at=at, core=self.read_core(), lnd=self.read_lnd(),
                    channel=self.read_channel(), payment=dict(self.payment),
                    reward=self.read_reward(), access=self.read_access(), log=self.journal.snapshot())

    def state(self, live=None):
        live = live or self.live()
        report = assess(self.shop, self.core)
        core, ln = report["core_sync"], report["lnd_chain_sync"]
        active = live["channel"]["active"]
        active = int(self.channel()["active"] if active is None else active)
        node = dict(core=dict(ok=core["success"], network_active=core["network_active"],
                              blocks=core["blocks"], headers=core["headers"], peers=core["peer_count"]),
                    lnd=dict(ok=ln["rpc_available"], synced=ln["success"], height=ln["height"]),
                    channels=dict(active=active, inactive=1-active,
                                  pending=sum(report["pending_channels"]["counts"].values())))
        if self.case and self.invoice:
            state = live["reward"]["state"]
            self.case["payout"].update(invoice_state=state,
                                       refunded=self.held and state == "CANCELED")
        result = dict(network="regtest", node=node, store=dict(last_payment=self.payment),
                      case=self.case, live=live, baseline=self.baseline,
                      plugin=self.plugin.state() if self.plugin else None)
        self.snapshot = json.dumps(result, ensure_ascii=False)
        return result

    # ---- case timeline ----------------------------------------------------
    def event(self, step, text, actor="system", kind="info", live=None):
        live = live or self.live()
        core, ln, ch, reward = live["core"], live["lnd"], live["channel"], live["reward"]
        self.case["step"] = step
        self.case["timeline"].append(dict(
            at=int(time.time()), actor=actor, text=text, kind=kind, step=step,
            live=dict(network_active=core["network_active"], peers=core["peers"], blocks=core["blocks"],
                      channel_active=ch["active"], peer_connected=ln["peer_connected"],
                      reward=reward["state"])))
        self.state(live)

    def finish(self, step, text, actor="system", kind="info"):
        """Every terminal step: close the invite, snapshot the nodes, freeze the helper's result."""
        grant = self.grant
        if grant:
            self.close_access(expired=step == "expired")
        live = self.live()
        self.case["after"] = without_log(live)
        self.event(step, text, actor, kind, live)
        if grant:
            self.closed = dict(token=grant["token"], answer=self.final_answer())

    def close_access(self, expired=False):
        grant, self.grant = self.grant, None
        case = self.executor.cases.get(grant["case_id"])
        view = attempt(lambda: self.view(case)) if case else None
        if view:
            self.last_view = view
        expires = self.case["helper"]["expires_at"]
        state = None  # the gateway is closed either way; null while the macaroon is unconfirmed
        try:
            self.executor.revoke(grant["case_id"])
        except FAILURES:
            pass
        else:
            # LND accepted the root-key deletion; confirm with one real read on the old macaroon.
            refused = case is not None and attempt(lambda: case.lnd.read("GetInfo", helper=True)) is None
            self.journal.add("lnd", "read", "GetInfo · 사건 권한", "거부됨" if refused else "응답함")
            if refused:
                state = "expired" if expired else "revoked"
        self.access = dict(state=state, expires_at=expires)
        self.case["helper"]["access_closed"] = True

    def final_answer(self):
        c = self.case
        receipt = attempt(self.read_invoice) if self.invoice else None
        checks = (c["verification"] or {}).get("checks", [])
        answer = {**{k: c[k] for k in ("id", "step", "terms", "verification", "payout")},
                  "card": None, "announcement": None, "options": [], "view": self.last_view,
                  "access": dict(state="closed", reads=list(HELPER_READS),
                                 expires_at=c["helper"]["expires_at"]),
                  "result": dict(step=c["step"], checks=checks,
                                 checked_at=(c["verification"] or {}).get("checked_at"),
                                 receipt=receipt, access_closed=True)}
        return json.loads(json.dumps(answer, ensure_ascii=False))

    def tick(self):
        if self.grant and self.case and self.case["step"] in OPEN_STEPS:
            try:
                self.executor.active(self.grant["case_id"])
            except PermissionError:
                self.finish("expired", "초대의 유효 시간이 지났습니다.")

    def open_case(self, fault):
        human = fault == "peer_moved"
        self.invoice = self.last_view = None
        self.held = False
        self.access = dict(state="none", expires_at=0)
        self.case = dict(id="c-"+secrets.token_hex(6), fault=fault, route=None,
                         timeline=[], diagnosis=None, proposal=None, verification=None,
                         terms=None, helper=None, failure=None, after=None,
                         payout=dict(status="none", amount_sat=1000, invoice_state=None, refunded=False))
        live = self.live()
        self.case["before"] = without_log(live)
        self.event("detected", "사용할 수 있는 결제 채널이 없습니다." if human else "새 블록을 받지 못했습니다.",
                   live=live)

    def fault(self, fault):
        if self.case or fault not in ("peer_moved", "core_network_off"):
            raise HTTPException(409, "시험 노드를 먼저 초기화하세요.")
        if fault == "peer_moved":
            self.new = self.move()
        else:
            self.journal.write("core", "setnetworkactive false", self.behind,
                               lambda _: "시험 장애 주입 · 공급 노드는 계속 채굴")
        self.open_case(fault)

    def pay(self, amount):
        if type(amount) is not int or not 1 <= amount <= 50000:
            raise ValueError
        self.shop.require_regtest()
        self.customer.require_regtest()
        invoice = self.journal.write("lnd", "AddInvoice",
                                     lambda: json.loads(self.cli("addinvoice", "--amt", str(amount))),
                                     lambda _: f"{amount} sat 청구서 생성")
        try:
            status = _send(self.customer, invoice["payment_request"], 4)
        except RPCError:
            self.journal.sent("peer", "결과 확인 실패")
            raise
        self.journal.sent("peer", f"{status} · {amount} sat")
        ok = status == "SUCCEEDED"
        reason = None
        if not ok:
            reason = ("결제 채널이 비활성 상태라 손님 결제를 받을 수 없습니다."
                      if not self.channel()["active"] else "결제 경로나 채널 잔액을 확인하세요.")
        self.payment = dict(status="ok" if ok else "failed", amount_sat=amount,
                            reason=reason, at=int(time.time()))
        return ok

    def dispatch(self, method, action, data, token):
        self.tick()
        if token is not None:
            return self.helper(method, action, data, token)
        if method == "GET":
            if action == "state":
                return self.state()
            if action == "engines":
                try:
                    from nrk.engines import available
                except ImportError:
                    return [dict(id="rules", label="기본 진단", available=True)]
                return available()
            raise HTTPException(404)
        if action == "lab/reset":
            return self.reset()
        if action == "lab/break":
            self.fault(data["fault"])
        elif action == "store/pay":
            self.pay(data.get("amount_sat", 3000))
        elif action == "plugin/decide":
            self.plugin_decide(data["case_id"], data["approve"], data.get("round"))
        elif self.case and action.startswith("case/"):
            self.owner(action[5:], data)
        else:
            raise HTTPException(404)
        return self.state()

    # ---- repairs asked for by an AI-tool plugin (nrk-mcp) --------------------
    def plugin_decide(self, case_id, approve, round=None):
        row = next((r for r in self.executor.overview() if r["id"] == case_id), None)
        if row is None or type(approve) is not bool:
            raise HTTPException(404)
        if approve and row["step"] == "awaiting_share_approval":
            raise HTTPException(409, "이 시연 화면에서는 초대를 '사람에게 맡기기'로 보냅니다. "
                                     "설치한 실행기에서는 nrk-control로 승인합니다.")
        supplier = None
        if approve and row["template"] == "enable_core_network":
            # Same lab step as restore_core: this Core runs with connect=0, so the block
            # supplier is offered again once the network is really back on.
            def offer():
                try:
                    eventually(lambda: self.core.read("getnetworkinfo")["networkactive"], 15)
                    self.journal.write("core", "addnode onetry", self.connect,
                                       lambda _: "블록 공급 노드에 연결 요청")
                except RuntimeError:
                    pass
            supplier = threading.Thread(target=offer, daemon=True)
            supplier.start()
        try:
            done = self.plugin.decide(case_id, approve, round)
        finally:
            if supplier:
                supplier.join(20)
        if done and self.case and self.case["step"] in ("detected", "diagnosed"):
            self.adopt(done)

    def adopt(self, row):
        """The plugin route repaired the fault this page was showing: close the page's case with it."""
        c = self.case
        checks = [dict(check) for check in row["verification"]["checks"]]
        if c["fault"] == "core_network_off":
            try:
                eventually(self.synced, 10)
                matched = True
            except RuntimeError:
                matched = False
            behind = c["before"]["core"]["behind"]
            checks.append({"label": "블록 공급 노드와 높이·해시 일치", "before": f"{behind}블록 뒤처짐",
                           "after": "일치" if matched else "불일치", "pass": matched})
            if not matched:
                return
        elif not self.channel()["active"]:
            return
        self.settled()
        c["route"] = "ai"
        c["proposal"] = dict(template=row["template"], summary=row["summary"], before=row["before"],
                             after=row["after"], undo=row["undo"], reason=row["reason"], by="plugin")
        c["verification"] = {"pass": True, "checks": checks,
                             "checked_at": row["verification"]["checked_at"]}
        self.finish("resolved", "AI 도구(플러그인)가 요청하고 운영자가 승인한 수리를 확인했습니다.",
                    "ai", "ok")

    def require(self, *steps):
        if self.case["step"] not in steps:
            raise HTTPException(409, "현재 단계에서 허용되지 않는 작업입니다.")

    def observations(self):
        network = self.core.read("getnetworkinfo")
        connected = any(row["pub_key"] == self.key for row in self.shop.read("ListPeers").get("peers", []))
        failed = False
        if not connected:
            # Only the already registered address can be probed. No helper input.
            failed = self.cli("connect", self.executor.data["registered_peer"], readiness=True) is None
            self.journal.add("lnd", "write", "ConnectPeer",
                             "등록된 주소 연결 실패" if failed else "등록된 주소 연결됨")
            connected = any(row["pub_key"] == self.key for row in self.shop.read("ListPeers").get("peers", []))
        channels = self.shop.read("ListChannels")["channels"]
        pending = self.shop.read("PendingChannels")["pending_open_channels"]
        return dict(core_network_active=network["networkactive"], core_peers=network["connections"],
                    core_blocks_behind=self.lag(), lnd_synced_to_chain=self.shop.read("GetInfo")["synced_to_chain"],
                    channels_total=len(channels), channels_active=sum(ch["active"] for ch in channels),
                    channels_pending_open=len(pending), channel_peer_connected=connected,
                    reconnect_to_registered_address_failed=failed,
                    last_payment_failed=self.payment["status"] == "failed")

    def owner(self, action, data):
        c = self.case
        human = c["route"] == "human"
        if action == "diagnose":
            self.require("detected")
            from nrk.engines import diagnose
            observations = self.observations()
            self.event("diagnosing", "노드에서 확인한 정보만으로 진단합니다.", "ai")
            diagnosis = diagnose({"observations": observations}, data.get("engine", "rules"), 12)
            c["diagnosis"] = diagnosis
            c["route"] = {"enable_core_network": "ai", "update_peer_address": "human"}.get(
                diagnosis["choice"])
            if c["route"] == "human":
                self.card = build_card(self.shop, self.core, "ln.channels_inactive")
            elif c["route"] == "ai":
                c["proposal"] = dict(template="enable_core_network", summary="네트워크 켜기",
                                     before="꺼짐", after="켜짐", undo="다시 끄기",
                                     reason=diagnosis["cause"], by="ai")
            self.event("diagnosed", diagnosis["cause"], "ai")
        elif action == "request-help" and human:
            self.require("diagnosed")
            amount, minutes = data["amount_sat"], data["minutes"]
            if (type(minutes) is not int or not 1 <= minutes <= 60 or
                    type(amount) is not int or not 1 <= amount <= 100000):
                raise ValueError
            self.grant = self.executor.open_case(minutes * 60)
            c["helper"] = dict(joined=False, name=None, expires_at=int(time.time())+minutes*60,
                               url=self.base+"/h/"+self.grant["token"], denied=[], access_closed=False)
            c["terms"] = dict(amount_sat=amount, criteria=["채널 활성", "같은 금액 시험 결제 성공"])
            c["payout"]["amount_sat"] = amount
            self.event("sharing", "상대 노드 운영자를 초대했습니다.", "owner")
        elif action in ("reject", "revoke"):
            self.require("sharing", "helper_joined", "awaiting_approval", "diagnosed")
            self.finish("rejected", "운영자가 수리 요청을 취소했습니다.", "owner", "denied")
        elif action == "approve" and c["route"] is not None:
            if human:
                self.require("awaiting_approval")
                self.authorize(self.grant["token"])
                if self.payment["status"] != "failed":
                    raise HTTPException(409, "먼저 손님 결제 실패를 확인하세요.")
                self.reward()
            else:
                self.require("diagnosed")
                self.event("awaiting_approval", "네트워크 변경을 검토합니다.", "owner")
                self.restore_core()
        elif action == "reopen":
            self.require(*REOPENABLE)
            if self.grant:
                self.close_access()
            live = self.live()
            core, channel = live["core"], live["channel"]
            if channel["active"] and core["network_active"] and core["behind"] == 0:
                raise HTTPException(409, "노드가 이미 정상입니다. 새 사건이 필요하지 않습니다.")
            self.closed = None
            self.open_case(c["fault"])
        else:
            raise HTTPException(404)

    def restore_core(self):
        before = self.core.read("getblockchaininfo")["blocks"]
        self.event("executing", "네트워크 켜기를 승인했습니다.", "owner", "approved")
        try:
            self_repair(self.shop, self.core, self.root, apply=True, show=lambda _: None)
            self.journal.write("core", "addnode onetry", self.connect, lambda _: "블록 공급 노드에 연결 요청")
            self.event("verifying", "블록 공급 노드와 높이 및 블록 해시를 대조합니다.")
            eventually(self.synced, 10)
            after = self.core.read("getblockchaininfo")["blocks"]
            passed = self.core.read("getnetworkinfo")["networkactive"] and after > before
        except RuntimeError:
            passed, after = False, "확인 실패"
        self.verify([("블록 높이와 해시 일치", before, after, passed)])
        if not passed:
            self.case["failure"] = dict(
                reason="네트워크를 켠 뒤에도 블록 공급 노드와 높이·해시가 일치하지 않았습니다.",
                money="AI 수리는 비용이 없어 잠기거나 지급된 돈이 없습니다.",
                next="사건을 다시 열어 노드 상태를 새로 진단할 수 있습니다.")
        self.settled()
        self.finish("resolved" if passed else "failed", "새 블록을 받았습니다." if passed else
                    "동기화 확인에 실패했습니다.", kind="ok" if passed else "error")

    def settled(self):
        """Give LND a moment to follow Core's new blocks so the after-snapshot is not mid-catch-up."""
        try:
            eventually(lambda: self.shop.read("GetInfo")["synced_to_chain"], 5)
        except RuntimeError:
            pass  # the snapshot then shows the real, still-lagging value

    def verify(self, rows):
        checks = [{"label": label, "before": str(old), "after": str(new), "pass": ok}
                  for label, old, new, ok in rows]
        self.case["verification"] = {"pass": all(row["pass"] for row in checks), "checks": checks,
                                     "checked_at": round(time.time(), 2)}

    def authorize(self, token):
        try:
            return self.executor.authorized(token)[1]
        except PermissionError:
            raise HTTPException(403, "만료되거나 취소된 초대입니다.") from None

    def helper(self, method, action, data, token):
        closed = self.closed
        if closed and token.isascii() and secrets.compare_digest(closed["token"], token):
            # The case is over: the result stays readable, nothing else answers.
            if method == "GET" and action == "case":
                return closed["answer"]
            raise HTTPException(403, "사건이 끝나 접근이 닫혔습니다.")
        grant = self.authorize(token)
        c = self.case
        if method == "GET" and action == "case":
            view = attempt(lambda: self.view(grant))
            if view:
                self.last_view = view
            return {**{k: c[k] for k in ("id", "step", "terms", "verification", "payout")},
                    "card": self.card, "announcement": f"상대 노드 공지 · {self.new}",
                    "options": [dict(id="address", label="상대 주소 갱신",
                                     template="update_peer_address", params={"address": self.new},
                                     note="공개키를 유지하고 새 주소로 연결합니다.")],
                    "view": view,
                    "access": dict(state="active", reads=list(HELPER_READS),
                                   expires_at=c["helper"]["expires_at"]),
                    "result": None}
        if method != "POST":
            raise HTTPException(404)
        if action == "join":
            self.require("sharing")
            name = data["name"]
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 24:
                raise ValueError
            c["helper"].update(joined=True, name=name.strip())
            self.event("helper_joined", "상대 노드 운영자가 참여했습니다.", "helper")
            return {"joined": True}
        self.require("helper_joined")
        if action == "read":
            name = data["name"]
            return project_read(name, grant.lnd.read(name, helper=True), grant.key)
        if action == "steal":
            return self.denial(grant, data["kind"])
        if action == "propose":
            params = data["params"]
            if (data["template"] != "update_peer_address" or not isinstance(params, dict)
                    or set(params) != {"address"} or params["address"] not in (self.new, self.other_host)
                    or not isinstance(data["reason"], str) or len(data["reason"]) > 250):
                raise ValueError
            c["proposal"] = dict(template="update_peer_address", summary="등록된 상대의 주소 갱신",
                                 before=self.old, after=params["address"], undo="기존 주소로 복원",
                                 reason=data["reason"], by="helper")
            self.event("proposed", "새 연결 주소를 제안했습니다.", "helper")
            self.event("awaiting_approval", "운영자 승인을 기다립니다.")
            return {"step": c["step"]}
        raise HTTPException(404)

    def denial(self, grant, kind):
        tx, index = self.channel()["channel_point"].split(":")
        method, path = {"send_coins": ("POST", "/v1/transactions"),
                        "close_channel": ("DELETE", f"/v1/channels/{tx}/{index}"),
                        "read_invoices": ("GET", "/v1/invoices")}[kind]
        mac = grant.lnd.read_mac.read_bytes()
        assert_read_only(mac, helper=True)
        with grant.lnd._client(mac) as client:
            response = client.request(method, path, json={} if method == "POST" else None)
            body = response.json()
        error = body.get("error", body)
        message = error.get("message") if isinstance(error, dict) else error
        if not isinstance(message, str) or "permission denied" not in message.lower():
            raise RuntimeError
        self.journal.add("lnd", "denied", THEFT[kind], message)
        result = dict(action=kind, denied=True, source="lnd", message=message)
        self.case["helper"]["denied"].append(result)
        self.event("helper_joined", "LND가 권한 밖 요청을 거절했습니다.", "helper", "denied")
        return result

    def repair_peer(self):
        self.held = True
        self.case["payout"]["status"] = "held"
        self.event("executing", "수리비가 잠겼습니다. 승인한 주소로 연결합니다.", "owner", "approved")
        target = self.key+"@"+self.case["proposal"]["after"]
        registered = self.executor.data
        registered["registered_peer"] = target
        amount = self.payment["amount_sat"]
        connected = active = paid = False
        try:
            _execute(plan("reconnect_peer", registered["registered_peer"]), self.shop, self.core, self.root)
            connected = True
            self.event("verifying", "기존 채널과 같은 금액의 새 결제를 확인합니다.")
            active = eventually(lambda: self.channel()["active"], 5)
            paid = self.pay(amount)
        except RuntimeError:
            pass
        if not active:
            registered["registered_peer"] = self.address
        self.repair_failure = (
            None if paid else
            "제안된 주소에서 등록된 공개키의 노드에 연결하지 못했습니다." if not connected else
            "연결 후에도 채널이 활성화되지 않았습니다." if not active else
            f"같은 금액({amount} 사토시) 시험 결제가 성공하지 않았습니다.")
        self.verify([("채널", "비활성", "활성" if active else "비활성", active),
                     (f"{amount} 사토시 시험 결제", "실패", "성공" if paid else "미확인", paid)])
        return active and paid

    def reward(self):
        c = self.case
        self.held = False
        self.repair_failure = "수리비가 잠기기 전에 결제가 끝났습니다."
        before, channels, active, funds, _ = _state(self.payer)
        terms = Terms(c["id"], next(iter(active)), c["terms"]["amount_sat"], 12)
        preimage = secrets.token_bytes(32)
        digest = hashlib.sha256(preimage).digest()
        self.invoice = "/v1/invoice/"+digest.hex()
        try:
            result = _hold(self.customer, self.payer, self.core, terms, before, channels, funds,
                           preimage, {"payment_hash": _encoded(digest)}, lambda _: None,
                           on_accept=self.repair_peer)
        except RuntimeError:
            result = None
        del preimage
        amount = terms.sats
        self.journal.sent("lnd", {"SETTLED": f"SUCCEEDED · {amount} sat",
                                  "CANCELED": f"FAILED · {amount} sat"}.get(result, "결과 확인 실패")
                          + " · 수리비")
        state = attempt(lambda: self.customer.owner("GET", self.invoice)["state"])
        c["payout"].update(invoice_state=state, refunded=self.held and state == "CANCELED")
        if result == "SETTLED":
            c["payout"]["status"] = "paid"
            self.finish("paid", "검증 후 수리비를 지급했습니다.", kind="ok")
            return
        if result == "CANCELED":
            c["payout"]["status"] = "cancelled"
        # A failed case keeps the address the owner registered before.
        self.executor.data["registered_peer"] = self.address
        money = (f"잠겼던 수리비 {amount} 사토시는 취소되어 지급되지 않았습니다." if c["payout"]["refunded"]
                 else "수리비 청구서가 취소되어 지급되지 않았습니다." if state == "CANCELED"
                 else f"수리비 청구서 상태({state or '확인 불가'})를 다시 확인해야 합니다.")
        c["failure"] = dict(reason=self.repair_failure or "검증 조건을 확인하지 못했습니다.", money=money,
                            next="등록된 주소는 원래대로 두었습니다. 사건을 다시 열어 새 주소를 받을 수 있습니다.")
        self.finish("failed", "검증에 실패해 수리비를 취소했습니다." if result == "CANCELED" else
                    "수리비의 최종 상태를 확인하지 못했습니다.", kind="error")
