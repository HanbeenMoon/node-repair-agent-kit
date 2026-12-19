"""Operator-owned Linux daemon. The agent and helper have no privileged RPC surface."""

import argparse
import fcntl
import html
import ipaddress
import json
import os
import secrets
import signal
import socket
import socketserver
import stat
import struct
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .gateway import project_read, pseudonym
from .payment import issue_grant
from .permissions import HELPER_READS, PAYER_PERMISSIONS, macaroon_permissions
from .repair import DENIED, _execute, faults, plan
from .rpc import WRITE_GUARD, config, peer_address
from .settlement import Offer

MAX_REQUEST = 4096
BODY_TIMEOUT = 5
FAILURE = "사건 요청, 접근 권한 또는 노드 상태를 확인하세요."
OUTCOME = {
    "executed": "승인한 작업을 실행했습니다. 재검사 결과는 사건 상태에서 확인하세요.",
    "rejected": "거절했습니다. 노드는 바뀌지 않았습니다.",
    "recovered_before_execution": "실행 전에 이미 회복되어 아무것도 실행하지 않았습니다. 비용 0 sat.",
    "failed": "실행하지 않았습니다. 사건 상태의 안내를 확인하세요.",
}
AGENT_TEMPLATES = ("enable_core_network", "reconnect_peer")
REQUIRED = {"enable_core_network": "core.network_disabled",
            "reconnect_peer": "ln.disconnected_known_peer",
            "update_peer_address": "ln.disconnected_known_peer"}
DECIDABLE = ("awaiting_share_approval", "proposed", "awaiting_approval")
EXPIRABLE = (*DECIDABLE, "sharing")
OPEN_STEPS = (*EXPIRABLE, "executing", "verifying")
# The one execution of a case has been approved and is running or settling.
IN_FLIGHT = ("executing", "verifying", "holding")
AGENT_CONNECTIONS = 8
AGENT_SECONDS = 600
VERIFY_SECONDS = 10
RECENT_SECONDS = 3600
APPROVE_AT = ("대화창의 동의로는 실행되지 않습니다. 운영자가 대화창 밖의 운영자 화면이나 "
              "nrk-control(pending, decide)에서 이번 한 번 승인하거나 거절해야 합니다.")
NOT_OBSERVED = "현재 노드에서 제안한 장애를 확인할 수 없습니다."
PENDING = ("운영자 결정을 기다리거나 진행 중인 제안이 있어 새 제안을 받을 수 없습니다. "
           "그 제안이 끝난 뒤 다시 제안하세요.")
STALE = "검토한 뒤에 제안이 바뀌었습니다. pending으로 지금 제안을 다시 확인한 뒤 결정하세요."
NEEDS_ROUND = ("돕는 사람의 제안을 승인할 때는 pending에서 본 round 값을 함께 보내세요. "
               '예: {"op":"decide","case_id":"…","approve":true,"round":1}')
NO_INVOICE = ("수리비 인보이스가 아직 없어 승인할 수 없습니다. 돕는 사람이 자기 노드에서 "
              "인보이스를 만들어 보낸 뒤 다시 승인하세요.")
# The owner side of a paid case decodes the helper's invoice and sends one hold
# payment (fee limit 0, one part) on a code-fixed path; repair templates that move
# funds stay denied (repair.DENIED).
EXECUTOR_PERMISSIONS = {
    ("uri", "/lnrpc.Lightning/" + name)
    for name in (*HELPER_READS, "ConnectPeer", "ExportAllChannelBackups",
                 "BakeMacaroon", "DeleteMacaroonID")
} | PAYER_PERMISSIONS
# Offer.status -> payout status shown to owner, agent and helper.
PAYOUT = {"none": "none", "invoice": "none", "held": "held", "released": "held",
          "paid": "paid", "cancelled": "cancelled", "unknown": "unknown"}
PAID_NOTES = {
    "paid": "재검사를 통과해 수리비를 지급했습니다.",
    "unpaid": "지급하지 않았습니다. 묶였던 수리비는 내 노드로 돌아옵니다.",
    "holding": "지급 확인 중입니다. 같은 결제를 다시 읽을 뿐 두 번 보내지 않습니다.",
}


class Refused(ValueError):
    """A refusal whose Korean text carries no node or credential data."""


class CodeApproval:
    """Generate a code for delivery over the operator's private socket."""

    def issue(self):
        return secrets.token_urlsafe(18)

    def verify(self, expected, supplied):
        return secrets.compare_digest(expected.encode(), supplied.encode())


@dataclass(frozen=True)
class Case:
    root_id: int
    lnd: object
    expires: float
    token: str
    key: bytes
    proposal: dict | None = None
    code: str | None = None


class Executor:
    def __init__(self, state, lnd, core, data, *, approval=None, clock=time.monotonic):
        self.state = state
        self.lnd = lnd
        self.core = core
        self.data = data
        self.approval = approval if approval is not None else CodeApproval()
        self.clock = clock
        self.cases = {}
        # Case records for every route: step, verification and payout as observed.
        self.records = {}
        self.agent_seconds = AGENT_SECONDS
        self.verify_seconds = VERIFY_SECONDS
        # Paid cases: one settlement.Offer per case, and the case tokens kept so
        # /settlement and /result answer after the case access has ended.
        self.offers = {}
        self.tokens = {}
        self.settle_seconds = 30
        self.lock = threading.Lock()

    def audit(self, surface, operation, result, case_id=None):
        record = json.dumps({
            "at": time.time(), "surface": surface, "operation": operation,
            "result": result, "case_id": case_id,
        }).encode() + b"\n"
        fd = os.open(self.state / "audit.jsonl",
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as stream:
            stream.write(record)
            stream.flush()
            os.fsync(stream.fileno())

    def checked(self, surface, operation, call):
        self.audit(surface, operation, "requested")
        try:
            result = call()
        except Exception:
            self.audit(surface, operation, "failed")
            raise
        self.audit(surface, operation, "completed")
        return result

    def require_matching_network(self):
        network = self.lnd.require_test_network()
        if self.core.read("getblockchaininfo")["chain"] != network:
            raise ValueError("실행기와 비트코인 노드의 네트워크가 일치해야 합니다.")
        return network

    # Case records -----------------------------------------------------------

    def _record(self, case_id, by, **fields):
        record = {"id": case_id, "by": by, "agent": by == "agent", "step": "sharing",
                  "template": None, "params": {}, "reason": "", "target": None,
                  "created_at": time.time(), "ended_at": None, "expires": float("inf"),
                  "executions": 0, "verification": None, "note": "", "code": None, "round": 0,
                  "payout": {"status": "none", "amount_sat": 0}, "minutes": None}
        record.update(fields)
        self.records[case_id] = record
        return record

    def _helper_record(self, case_id):
        # Called with self.lock held. Older callers insert Case objects directly.
        return self.records.get(case_id) or self._record(case_id, "helper")

    def _expire(self):
        ended = []
        with self.lock:
            now = self.clock()
            for record in self.records.values():
                if record["step"] not in EXPIRABLE:
                    continue
                case = self.cases.get(record["id"])
                limit = case.expires if case is not None else record["expires"]
                if now >= limit:
                    record.update(step="expired", code=None, ended_at=time.time(),
                                  note="승인 기한이 지나 아무것도 실행하지 않았습니다.")
                    ended.append(record["id"])
        for case_id in ended:
            self.audit("executor", "case", "expired", case_id)
            self._wrap_up(case_id)

    def _end(self, case_id, step, note, verification=None):
        with self.lock:
            record = self.records[case_id]
            record.update(step=step, note=note, ended_at=time.time(), code=None)
            if verification is not None:
                record["verification"] = verification
        self.audit("executor", "case", step, case_id)
        self._wrap_up(case_id)

    def _wrap_up(self, case_id):
        """A paid case ended: never pay if nothing was sent, and close the case access."""
        offer = self.offers.get(case_id)
        if offer is None:
            return
        offer.cancel()  # no-op once the one payment was attempted
        with self.lock:
            case = self.cases.pop(case_id, None)
        if case is None:
            return
        try:
            self.lnd.revoke(case.root_id)
            self.audit("executor", "revoke", "revoked", case_id)
        except Exception:
            # Gateway access is already gone; the macaroon still expires by itself.
            self.audit("executor", "revoke", "failed", case_id)

    def _project(self, record):
        case = self.cases.get(record["id"])
        offer = self.offers.get(record["id"])
        verification = record["verification"] or {"pass": None, "checked_at": None, "checks": []}
        payout = dict(record["payout"])
        if offer is not None:
            payout = {"status": PAYOUT[offer.status], "amount_sat": offer.sats}
        return {
            "case_id": record["id"], "step": record["step"], "template": record["template"],
            "verification": {"pass": verification["pass"],
                             "checked_at": verification["checked_at"],
                             "checks": [dict(row) for row in verification["checks"]]},
            "payout": payout, "cost_sat": payout["amount_sat"],
            "access_closed": case is None or self.clock() >= case.expires,
            "note": record["note"],
        }

    def status(self, case_id):
        self._expire()
        with self.lock:
            record = self.records.get(case_id) if isinstance(case_id, str) else None
            if record is None:
                raise Refused("사건을 찾을 수 없습니다.")
        self._recheck(case_id)
        with self.lock:
            return self._project(record)

    def _recheck(self, case_id):
        """Payout unknown: re-read the same payment in the background; never send again."""
        offer = self.offers.get(case_id)
        with self.lock:
            record = self.records.get(case_id)
            if (offer is None or record is None or record["step"] != "holding"
                    or record["ended_at"] is None or record.get("rechecking")):
                return
            record["rechecking"] = True

        def again():
            try:
                outcome = offer.finish(lambda: False)  # already decided: only re-reads
            except Exception:
                outcome = "unknown"
            with self.lock:
                record["rechecking"] = False
                if outcome in ("paid", "cancelled"):
                    step = "paid" if outcome == "paid" else "unpaid"
                    record.update(step=step, note=PAID_NOTES[step])
            if outcome in ("paid", "cancelled"):
                self.audit("executor", "case", record["step"], case_id)

        threading.Thread(target=again, daemon=True).start()

    def _describe(self, record):
        template = record["template"]
        if template == "enable_core_network":
            return {"summary": "비트코인 노드의 네트워크를 켭니다 (setnetworkactive true).",
                    "before": "네트워크 꺼짐 · 새 블록 못 받음",
                    "after": "네트워크 켜짐 · 피어 연결",
                    "undo": "원하면 네트워크를 다시 끌 수 있습니다 (setnetworkactive false)."}
        if template == "reconnect_peer":
            return {"summary": "등록된 상대에 한 번 다시 연결합니다. 채널과 잔액은 그대로 둡니다.",
                    "before": "상대 연결 끊김 · 채널 비활성",
                    "after": "상대 연결 · 같은 채널 활성",
                    "undo": "연결은 운영자가 끊을 수 있습니다. 상대가 접속 시도를 볼 수 있고 "
                            "연결을 다시 끊어도 접속 기록은 남을 수 있습니다."}
        if template == "update_peer_address":
            old = (record["target"] or "@").split("@", 1)[1]
            return {"summary": "등록된 상대의 공개키는 그대로 두고 연결 주소만 바꿔 한 번 연결합니다.",
                    "before": f"등록 주소 {old}",
                    "after": f"새 주소 {record['params'].get('address', '')} (재검사 통과 후 등록)",
                    "undo": "재검사에 실패하면 기존 주소를 그대로 둡니다. "
                            "성공한 뒤에도 운영자가 기존 주소로 되돌릴 수 있습니다."}
        if record["minutes"] is not None:
            return {"summary": f"상대 노드 운영자에게 {record['minutes']}분 동안 보기 전용 초대를 보냅니다.",
                    "before": "공유 없음",
                    "after": "사건 하나, 보기 전용, 시간 제한 초대",
                    "undo": "운영자가 언제든 초대를 철회할 수 있습니다."}
        return {"summary": "", "before": "", "after": "", "undo": ""}

    def overview(self):
        """Owner surfaces only: open and recently finished cases."""
        self._expire()
        now = time.time()
        rows = []
        with self.lock:
            for record in sorted(self.records.values(), key=lambda row: row["created_at"]):
                if (record["step"] not in OPEN_STEPS and record["ended_at"] is not None
                        and now - record["ended_at"] > RECENT_SECONDS):
                    continue
                projection = self._project(record)
                rows.append({"id": record["id"], "by": record["by"], "step": record["step"],
                             "template": record["template"], **self._describe(record),
                             "reason": record["reason"],
                             "cost_sat": projection["cost_sat"],
                             "verification": projection["verification"],
                             "payout": projection["payout"],
                             "created_at": int(record["created_at"]),
                             "round": record["round"]})
        return rows

    # Agent route --------------------------------------------------------------

    def agent(self, request):
        """Agent operations. The agent can ask, never run."""
        if not isinstance(request, dict):
            raise Refused(FAILURE)
        operation = request.get("op")
        if operation == "propose":
            if set(request) != {"op", "template", "rationale"}:
                raise Refused("에이전트 제안에는 명령 이름과 이유만 넣을 수 있습니다. 인자는 받지 않습니다.")
            return self.agent_propose(request["template"], request["rationale"])
        if operation == "status" and set(request) == {"op", "case_id"}:
            record = self.records.get(request["case_id"]) if isinstance(request["case_id"], str) else None
            if record is None or not record["agent"]:
                raise Refused("사건을 찾을 수 없습니다.")
            return self.status(request["case_id"])
        if operation == "request_help" and set(request) == {"op", "amount_sat", "minutes"}:
            return self.request_help(request["amount_sat"], request["minutes"])
        raise Refused(FAILURE)

    def _agent_action(self, template):
        if template == "reconnect_peer":
            return plan(template, self.data.get("registered_peer"))
        return plan(template)

    def agent_propose(self, template, rationale):
        if not isinstance(template, str) or not isinstance(rationale, str):
            raise Refused("제안 형식을 확인하세요.")
        if template in DENIED:
            raise Refused("자금·백업 복구·권한 관리 명령은 차단됩니다.")
        if template not in AGENT_TEMPLATES:
            raise Refused("에이전트는 enable_core_network, reconnect_peer만 제안할 수 있습니다.")
        if not 1 <= len(rationale.strip()) <= 400:
            raise Refused("제안 이유는 1자 이상 400자 이하로 적어 주세요.")
        self.require_matching_network()
        try:
            action = self._agent_action(template)
        except ValueError:
            raise Refused("등록된 상대가 없어 재연결을 제안할 수 없습니다.") from None
        if REQUIRED[template] not in faults(self.lnd, self.core, action.peer_key):
            raise Refused(NOT_OBSERVED)
        self._expire()
        with self.lock:
            if any(row["agent"] and row["step"] in OPEN_STEPS for row in self.records.values()):
                raise Refused("이미 진행 중인 에이전트 사건이 있습니다. 그 사건이 끝난 뒤 다시 요청하세요.")
            record = self._record(
                secrets.token_hex(16), "agent", step="awaiting_approval", template=template,
                reason=rationale.strip(), expires=self.clock() + self.agent_seconds,
                target=self.data.get("registered_peer") if action.peer_key else None)
        self.audit("agent", template, "proposed", record["id"])
        return {"case_id": record["id"], "step": "awaiting_approval", "approve_at": APPROVE_AT}

    def request_help(self, amount_sat, minutes):
        if (type(amount_sat) is not int or not 1 <= amount_sat <= 100_000
                or type(minutes) is not int or not 1 <= minutes <= 60):
            raise Refused("수리비는 1~100,000 sat, 기간은 1~60분으로 적어 주세요.")
        self._expire()
        with self.lock:
            if any(row["agent"] and row["step"] in OPEN_STEPS for row in self.records.values()):
                raise Refused("이미 진행 중인 에이전트 사건이 있습니다. 그 사건이 끝난 뒤 다시 요청하세요.")
            record = self._record(
                secrets.token_hex(16), "agent", step="awaiting_share_approval", minutes=minutes,
                expires=self.clock() + self.agent_seconds,
                payout={"status": "none", "amount_sat": amount_sat})
        self.audit("agent", "request_help", "drafted", record["id"])
        return {"case_id": record["id"], "step": "awaiting_share_approval"}

    # Owner decision, execution and verification ---------------------------------

    def decide(self, case_id, approve, *, wait=True, round=None):
        """Owner decision without a code; the caller already authenticated the owner.

        round is the proposal number the owner saw in overview(). When given, a decision
        for any other proposal is refused, so a late or repeated decision cannot approve
        a proposal that arrived after the owner looked.

        wait=False returns once the one execution has run; verification and,
        for a paid case, the hold and settlement continue in the background."""
        if type(approve) is not bool or not isinstance(case_id, str):
            raise ValueError(FAILURE)
        self._expire()
        claim = case = proposal = None
        with self.lock:
            record = self.records.get(case_id)
            if record is None:
                raise Refused("사건을 찾을 수 없습니다.")
            if round is not None and (type(round) is not int or round != record["round"]):
                raise Refused(STALE)
            if record["step"] == "awaiting_share_approval":
                claim = "share" if approve else "reject"
            elif record["step"] in DECIDABLE:
                if record["by"] == "helper":
                    case = self.cases.get(case_id)
                    if case is not None and case.proposal is not None and self.clock() < case.expires:
                        if approve and self._needs_invoice(case_id):
                            raise Refused(NO_INVOICE)
                        proposal = case.proposal
                        self.cases[case_id] = replace(case, code=None, proposal=None)
                        claim = "run" if approve else "reject"
                else:
                    claim = "run" if approve else "reject"
            if claim is not None:
                record["code"] = None
                record["step"] = {"share": "sharing", "run": "executing"}.get(claim, "rejected")
                if claim == "reject":
                    record.update(ended_at=time.time(),
                                  note="운영자가 거절했습니다. 노드는 바뀌지 않았습니다.")
        if claim is None:
            self.audit("owner", "decide", "ignored", case_id)
            return self.status(case_id)
        self.audit("owner", "decide", {"share": "shared", "run": "approved"}.get(claim, "rejected"),
                   case_id)
        if claim == "reject":
            self._wrap_up(case_id)
            return self.status(case_id)
        if claim == "share":
            try:
                # The drafted amount becomes the case terms (hold invoice, paid after verification).
                return self._grant(case_id, record["minutes"] * 60,
                                   sats=record["payout"]["amount_sat"])
            except Exception:
                self._end(case_id, "failed", "초대를 만들지 못했습니다. 공유한 것은 없습니다.")
                raise
        try:
            if proposal is None:
                action = self._agent_action(record["template"])
            else:
                action = self.action(case, proposal["template"], proposal["params"])
        except ValueError:
            self._end(case_id, "failed", "등록된 대상이 바뀌어 실행하지 않았습니다.")
            return self.status(case_id)
        return self._run(case_id, action, wait=wait)

    def _needs_invoice(self, case_id):
        offer = self.offers.get(case_id)
        return offer is not None and offer.status != "invoice"

    def _run(self, case_id, action, *, wait):
        record = self.records[case_id]
        try:
            self.require_matching_network()
            if record["target"] is not None and record["target"] != self.data.get("registered_peer"):
                raise Refused("등록된 대상이 바뀌어 실행하지 않았습니다.")
            if REQUIRED[action.template] not in faults(self.lnd, self.core, action.peer_key):
                self._end(case_id, "recovered_before_execution",
                          "실행 전에 이미 회복되어 아무것도 실행하지 않았습니다. 비용 0 sat.")
                return self.status(case_id)
            before = self._observe(action)
            if record["by"] == "helper":
                # A revoke between the approval and the write stops the write.
                self.active(case_id)
            if case_id in self.offers:
                # Identity, channel set and funds before the work (SPEC P2).
                self.offers[case_id].baseline()
        except Exception as exc:
            note = str(exc) if isinstance(exc, Refused) or str(exc) == WRITE_GUARD else (
                "실행 전 확인에 실패해 아무것도 실행하지 않았습니다.")
            self._end(case_id, "failed", note)
            return self.status(case_id)
        with self.lock:
            record["executions"] += 1
        note = ""
        try:
            _execute(action, self.lnd, self.core, self.state)
            self.audit("approval", action.template, "executed", case_id)
        except Exception as exc:
            # A refused or lost result is re-read below, never re-run.
            note = ("노드가 실행 요청을 거절했습니다. 다시 실행하지 않고 노드 상태를 다시 읽었습니다."
                    if getattr(exc, "status", None) else
                    "실행 결과를 받지 못했습니다. 다시 실행하지 않고 노드 상태를 다시 읽었습니다.")
            self.audit("approval", action.template, "unconfirmed", case_id)
        with self.lock:
            record["step"] = "verifying"
        if wait:
            self._verify(case_id, action, before, note)
        else:
            threading.Thread(target=self._verify, args=(case_id, action, before, note),
                             daemon=True).start()
        return self.status(case_id)

    def _observe(self, action):
        if action.template == "enable_core_network":
            network = self.core.read("getnetworkinfo")
            chain = self.core.read("getblockchaininfo")
            return {"active": network.get("networkactive") is True,
                    "peers": int(network.get("connections", 0)),
                    "blocks": int(chain["blocks"]), "headers": int(chain["headers"])}
        channels = {row["channel_point"]: row.get("active") is True
                    for row in self.lnd.read("ListChannels").get("channels", [])
                    if row.get("remote_pubkey") == action.peer_key}
        peers = {row["pub_key"] for row in self.lnd.read("ListPeers").get("peers", [])}
        return {"channels": channels, "connected": action.peer_key in peers}

    @staticmethod
    def _judge(action, before, after, executed=True):
        def row(label, old, new, ok):
            return {"label": label, "before": str(old), "after": str(new), "pass": bool(ok)}

        if action.template == "enable_core_network":
            def switch(value):
                return "켜짐" if value else "꺼짐"
            rows = [row("네트워크", switch(before["active"]), switch(after["active"]), after["active"]),
                    row("연결된 피어 수", before["peers"], after["peers"], after["peers"] >= 1),
                    # R1: reported separately, does not decide the result.
                    row("블록/헤더 높이 (판정 제외)", f"{before['blocks']}/{before['headers']}",
                        f"{after['blocks']}/{after['headers']}", after["blocks"] == after["headers"])]
            return rows, rows[0]["pass"] and rows[1]["pass"]
        targets = [point for point, up in before["channels"].items() if not up] or list(before["channels"])
        up_before = sum(before["channels"][point] for point in targets)
        up_after = sum(after["channels"].get(point) is True for point in targets)
        active = bool(targets) and up_after == len(targets)
        rows = [row("상대 연결", "연결됨" if before["connected"] else "끊김",
                    "연결됨" if after["connected"] else "끊김", after["connected"]),
                row("같은 채널 활성 (내 노드)", f"{up_before}/{len(targets)}",
                    f"{up_after}/{len(targets)}", active)]
        passed = after["connected"] and active
        if action.template == "update_peer_address":
            # The new address is verified only by our own connection to it succeeding;
            # a reconnection by any other path keeps the old address.
            passed = passed and executed
            rows.append(row("등록 주소", "기존 주소", "새 주소로 갱신" if passed else "기존 주소 유지",
                            passed))
        return rows, passed

    def _verify(self, case_id, action, before, note):
        offer = self.offers.get(case_id)
        window = offer.verify_seconds if offer is not None else self.verify_seconds
        deadline = time.monotonic() + window
        try:
            while True:
                rows, passed = self._judge(action, before, self._observe(action),
                                           executed=not note)
                if passed or time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
        except Exception:
            self._end(case_id, "failed", "재검사를 위해 노드를 읽지 못했습니다. 해결로 표시하지 않습니다.")
            return
        if passed and action.template == "update_peer_address":
            with self.lock:
                self.data["registered_peer"] = f"{action.peer_key}@{action.host}"
            self.audit("approval", "registered_peer", "updated", case_id)
        if not passed and not note:
            note = "재검사에서 복구를 확인하지 못했습니다. 다시 실행하지 않습니다."
        verification = {"pass": passed, "checked_at": time.time(), "checks": rows}
        if offer is None or not passed:
            # Unpaid route, or the work did not pass: nothing is ever sent.
            self._end(case_id, "resolved" if passed else "unresolved", note, verification)
            return
        with self.lock:
            self.records[case_id].update(step="holding", verification=verification)
        self.audit("executor", "case", "holding", case_id)
        self._pay(case_id, offer, action, before)

    def _pay(self, case_id, offer, action, before):
        """Work first, then lock the money over the repaired channel, re-check, then release."""
        try:
            offer.hold()
        except Exception:
            pass  # finish() below decides 'cancelled' when nothing was sent

        def verified():
            rows, passed = self._judge(action, before, self._observe(action))
            if passed:
                with self.lock:
                    self.records[case_id]["verification"] = {
                        "pass": True, "checked_at": time.time(), "checks": rows}
            return passed

        try:
            outcome = offer.finish(verified)
        except Exception:
            outcome = offer.status
        step = {"paid": "paid", "cancelled": "unpaid"}.get(outcome, "holding")
        self._end(case_id, step, PAID_NOTES[step])

    # Helper route (case grant, code approval) -------------------------------------

    def open_case(self, seconds, *, sats=None, verify_seconds=None):
        return self._grant(secrets.token_hex(16), seconds, sats=sats, verify_seconds=verify_seconds)

    def _offer(self, case_id, seconds, sats, verify_seconds):
        """Terms of a paid case: the receiver is the registered peer's key."""
        if verify_seconds is None:
            verify_seconds = max(1, min(60, self.verify_seconds))
        try:
            receiver, _ = peer_address(self.data.get("registered_peer") or "")
        except ValueError:
            raise Refused("등록된 상대가 없어 수리비 조건을 만들 수 없습니다.") from None

        def audit(event, payment_hash):
            self.audit("settlement", event, payment_hash, case_id)

        return Offer(self.lnd, self.core, sats=sats, verify_seconds=verify_seconds,
                     receiver=receiver, audit=audit, seconds=max(seconds, 300),
                     settle_seconds=self.settle_seconds)

    def _grant(self, case_id, seconds, *, sats=None, verify_seconds=None):
        self.require_matching_network()
        if type(seconds) is not int or not 1 <= seconds <= 86_400:
            raise ValueError("사건 조회는 1초부터 24시간까지 설정할 수 있습니다.")
        if sats is None and verify_seconds is not None:
            raise ValueError("확인 시간은 수리비와 함께 정합니다.")
        # Validate the terms before any credential is issued.
        offer = None if sats is None else self._offer(case_id, seconds, sats, verify_seconds)
        target = self.state / f"{case_id}.macaroon"
        expiry = self.clock() + seconds
        root_id = issue_grant(self.lnd, target, seconds)
        case = Case(root_id, replace(self.lnd, read_mac=target, admin_mac=None), expiry,
                    secrets.token_urlsafe(32), secrets.token_bytes(32))
        with self.lock:
            self.cases[case_id] = case
            self.tokens[case_id] = case.token
            record = self._helper_record(case_id)
            record["step"] = "sharing"
            if offer is not None:
                self.offers[case_id] = offer
                record["payout"] = {"status": "none", "amount_sat": offer.sats}
        self.audit("operator", "open", "issued", case_id)
        return {"case_id": case_id, "token": case.token}

    # Paid case on the gateway -------------------------------------------------------

    def receipt(self, token):
        """Case id for a case token, also after the case access ended (/settlement, /result)."""
        if not isinstance(token, str) or len(token) != 43 or not token.isascii():
            raise PermissionError(FAILURE)
        for case_id, known in self.tokens.copy().items():
            if secrets.compare_digest(known, token):
                return case_id
        raise PermissionError(FAILURE)

    def _paid(self, case_id):
        offer = self.offers.get(case_id)
        if offer is None:
            raise Refused("이 사건에는 수리비 조건이 없습니다.")
        return offer

    def terms(self, case_id):
        return self._paid(case_id).terms()

    def attach(self, case_id, body):
        offer = self._paid(case_id)
        if not isinstance(body, dict) or set(body) != {"payment_request"}:
            raise Refused("인보이스는 payment_request 하나만 보낼 수 있습니다.")
        with self.lock:
            record = self.records.get(case_id)
            if record is None or record["step"] not in (*DECIDABLE, "sharing"):
                raise Refused("지금은 인보이스를 받을 수 없는 단계입니다.")
        try:
            offer.attach(body["payment_request"])
        except ValueError as exc:
            self.audit("helper", "invoice", "refused", case_id)
            raise Refused(str(exc)) from None
        self.audit("helper", "invoice", "attached", case_id)
        return {"접수": True}

    def settlement(self, case_id):
        offer = self._paid(case_id)
        self._recheck(case_id)
        return {"payment_hash": offer.payment_hash, **offer.settlement()}

    def result(self, case_id):
        """What the helper may see when the case ends (SPEC U6)."""
        return self.status(case_id)

    def active(self, case_id):
        case = self.cases.get(case_id)
        if case is None or self.clock() >= case.expires:
            raise PermissionError(FAILURE)
        return case

    def revoke(self, case_id):
        with self.lock:
            case = self.cases.get(case_id)
            if case is None:
                raise ValueError(FAILURE)
            # Disable gateway access even if the node is temporarily unreachable.
            self.cases[case_id] = replace(case, expires=0)
        self.lnd.revoke(case.root_id)
        with self.lock:
            self.cases.pop(case_id, None)
            record = self.records.get(case_id)
            running = record is not None and record["step"] in IN_FLIGHT
            if record is not None and record["step"] in EXPIRABLE:
                record.update(step="rejected", code=None, ended_at=time.time(),
                              note="운영자가 초대를 철회했습니다. 노드는 바뀌지 않았습니다.")
        self.audit("operator", "revoke", "revoked", case_id)
        if not running:
            # Ending access and settling the payment are independent (SPEC P4): a case
            # whose one execution started settles when it ends.
            self._wrap_up(case_id)
        return {"폐기": True}

    def authorized(self, token):
        if len(token) != 43 or not token.isascii():
            raise PermissionError(FAILURE)
        for case_id, case in self.cases.copy().items():
            if secrets.compare_digest(case.token, token):
                return case_id, self.active(case_id)
        raise PermissionError(FAILURE)

    def action(self, case, template, params):
        if template == "enable_core_network" and params == {}:
            return plan(template)
        if template == "reconnect_peer" and set(params) == {"peer"}:
            peer = self.data.get("registered_peer")
            key, _ = peer_address(peer or "")
            if params["peer"] == pseudonym(case.key, "node", key):
                return plan(template, peer)
        if template == "update_peer_address" and set(params) == {"address"}:
            return plan(template, self.data.get("registered_peer"), params["address"])
        raise ValueError("등록된 수리 명령과 대상만 사용할 수 있습니다.")

    def propose(self, case_id, case, proposal):
        if (not isinstance(proposal, dict)
                or set(proposal) != {"case_id", "template", "params", "rationale"}
                or proposal["case_id"] != case_id or not isinstance(proposal["template"], str)
                or not isinstance(proposal["params"], dict)
                or not isinstance(proposal["rationale"], str)
                or not 1 <= len(proposal["rationale"].strip()) <= 400
                or case.code is not None):
            raise ValueError("사건에 허용된 제안 형식이 아닙니다.")
        self.action(case, proposal["template"], proposal["params"])
        with self.lock:
            if self.active(case_id) is not case:
                raise PermissionError(FAILURE)
            # What the owner reviews is what runs: a proposal awaiting the owner's
            # decision is never replaced, and none is taken while a run is in flight.
            if case.proposal is not None or self._helper_record(case_id)["step"] in IN_FLIGHT:
                raise Refused(PENDING)
            self.cases[case_id] = replace(case, proposal=proposal)
            record = self._helper_record(case_id)
            record.update(
                round=record["round"] + 1,
                by="helper", step="proposed", template=proposal["template"],
                params=dict(proposal["params"]), reason=proposal["rationale"].strip(),
                target=self.data.get("registered_peer"), verification=None, note="",
                ended_at=None)
        self.audit("helper", "proposal", "recorded", case_id)
        return {"접수": True}

    def prepare(self, case_id):
        code = self.approval.issue()
        self._expire()
        with self.lock:
            record = self.records.get(case_id)
            if record is not None and record["by"] == "agent":
                if record["step"] != "awaiting_approval" or record["template"] is None:
                    raise ValueError(FAILURE)
                record["code"] = code
                proposal = {"template": record["template"], "rationale": record["reason"]}
            else:
                case = self.active(case_id)
                if case.proposal is None:
                    raise ValueError(FAILURE)
                self.cases[case_id] = replace(case, code=code)
                self._helper_record(case_id)["step"] = "awaiting_approval"
                proposal = case.proposal
        self.audit("operator", "approval", "issued", case_id)
        return {"case_id": case_id, "code": code, "proposal": proposal}

    def pending_action(self, case_id):
        record = self.records.get(case_id)
        if record is not None and record["by"] == "agent":
            self._expire()
            if record["step"] != "awaiting_approval" or record["code"] is None:
                raise PermissionError(FAILURE)
            return None, self._agent_action(record["template"])
        case = self.active(case_id)
        if case.code is None or case.proposal is None:
            raise PermissionError(FAILURE)
        action = self.action(case, case.proposal["template"], case.proposal["params"])
        return case, action

    def approval_view(self, case_id):
        """What the owner's approval page shows for a case with a pending code."""
        case, action = self.pending_action(case_id)
        with self.lock:
            record = self.records.get(case_id) or {}
            described = self._describe(record) if record else {}
        display = action.display
        if action.peer_key is not None:
            target = pseudonym(case.key, "node", action.peer_key) if case else "등록된 상대"
            display = display.replace(f"{action.peer_key}@{action.host}", target)
        reason = case.proposal["rationale"] if case else record.get("reason", "")
        offer = self.offers.get(case_id)
        return {"display": display, "before": described.get("before", ""),
                "after": described.get("after", ""), "undo": described.get("undo", ""),
                "reason": reason, "cost_sat": offer.sats if offer else 0,
                "invoice": offer is not None and offer.status == "invoice"}

    def confirm(self, case_id, code, approve=True):
        case, action = self.pending_action(case_id)
        expected = case.code if case is not None else self.records[case_id]["code"]
        if not isinstance(code, str) or not self.approval.verify(expected, code):
            raise PermissionError(FAILURE)
        if approve and self._needs_invoice(case_id):
            raise Refused(NO_INVOICE)
        # Consume before touching either node. A retry requires a new proposal and code.
        with self.lock:
            if case is not None:
                if self.active(case_id) is not case:
                    raise PermissionError(FAILURE)
                self.cases[case_id] = replace(case, code=None, proposal=None)
                record = self._helper_record(case_id)
            else:
                record = self.records[case_id]
                if record["step"] != "awaiting_approval" or record["code"] != expected:
                    raise PermissionError(FAILURE)
            record["code"] = None
            record["step"] = "executing" if approve else "rejected"
            if not approve:
                record.update(ended_at=time.time(),
                              note="운영자가 거절했습니다. 노드는 바뀌지 않았습니다.")
        self.audit("approval", action.template, "confirmed" if approve else "rejected", case_id)
        if not approve:
            self._wrap_up(case_id)
            return self.status(case_id)
        # Execution is synchronous; the re-check continues in the background so
        # the approval page answers within its socket deadline.
        return self._run(case_id, action, wait=False)

    def operator(self, request):
        operation = request.get("op")
        if (operation == "open" and "seconds" in request
                and set(request) <= {"op", "seconds", "sats", "verify_seconds"}):
            return self.open_case(request["seconds"], sats=request.get("sats"),
                                  verify_seconds=request.get("verify_seconds"))
        if operation == "prepare" and set(request) == {"op", "case_id"}:
            return self.prepare(request["case_id"])
        if operation == "revoke" and set(request) == {"op", "case_id"}:
            return self.revoke(request["case_id"])
        if operation == "pending" and set(request) == {"op"}:
            return self.overview()
        if operation == "decide" and {"op", "case_id", "approve"} <= set(request) <= {
                "op", "case_id", "approve", "round"}:
            record = self.records.get(request["case_id"]) if isinstance(request["case_id"], str) else None
            if (record is not None and record["by"] == "helper" and request["approve"] is True
                    and "round" not in request):
                # A helper may propose again after a round ends; name the one you reviewed.
                raise Refused(NEEDS_ROUND)
            # A paid case holds and settles for longer than the socket client waits.
            return self.decide(request["case_id"], request["approve"],
                               wait=request["case_id"] not in self.offers,
                               round=request.get("round"))
        raise ValueError(FAILURE)


class Control(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        service = self.server.service

        def dispatch():
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            if uid != os.geteuid():
                raise PermissionError(FAILURE)
            return service.operator(json.loads(self.rfile.readline(MAX_REQUEST + 1)))

        try:
            result = service.checked("operator", "control", dispatch)
        except Exception as exc:
            result = {"오류": WRITE_GUARD if str(exc) == WRITE_GUARD else FAILURE}
        self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")


class AgentHandler(socketserver.StreamRequestHandler):
    """One JSON line in, one JSON line out, only from the agent's OS user."""

    def handle(self):
        self.request.settimeout(5)
        service = self.server.service

        def dispatch():
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            if uid != self.server.agent_uid:
                raise PermissionError(FAILURE)
            return service.agent(json.loads(self.read_line()))

        try:
            result = service.checked("agent", "agent", dispatch)
        except Refused as exc:
            result = {"오류": str(exc)}
        except Exception as exc:
            result = {"오류": WRITE_GUARD if str(exc) == WRITE_GUARD else FAILURE}
        self.wfile.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")

    def read_line(self):
        """One request line within BODY_TIMEOUT in total, not per received chunk."""
        deadline = time.monotonic() + BODY_TIMEOUT
        data = bytearray()
        try:
            while b"\n" not in data:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or len(data) > MAX_REQUEST:
                    raise ValueError(FAILURE)
                self.request.settimeout(remaining)
                chunk = self.request.recv(MAX_REQUEST + 1 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
        finally:
            self.request.settimeout(BODY_TIMEOUT)
        line = bytes(data).split(b"\n", 1)[0]
        if len(line) > MAX_REQUEST:
            raise ValueError(FAILURE)
        return line


class _AgentUnixServer(socketserver.ThreadingUnixStreamServer):
    """At most AGENT_CONNECTIONS requests at once; extra connections close at once."""

    daemon_threads = True

    def verify_request(self, request, client_address):
        return self.slots.acquire(blocking=False)

    def process_request(self, request, client_address):
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class AgentServer:
    """Serve Executor.agent on a Unix socket; any peer uid other than uid is refused."""

    def __init__(self, service, path, uid):
        self.service = service
        self.path = Path(path)
        self.uid = uid
        self.server = self.thread = None

    def __enter__(self):
        if self.path.is_socket():
            self.path.unlink()  # A previous executor died without cleaning up.
        server = _AgentUnixServer(str(self.path), AgentHandler)
        server.slots = threading.BoundedSemaphore(AGENT_CONNECTIONS)
        server.service, server.agent_uid = self.service, self.uid
        # The agent runs as another OS user; SO_PEERCRED decides who may talk.
        os.chmod(self.path, 0o666)
        self.server = server
        self.thread = threading.Thread(target=server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.path.unlink(missing_ok=True)


class Web(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_message(self, *_):
        # Default HTTP logging includes request paths supplied by clients.
        pass

    def do_GET(self):
        self.handle_request("GET")

    def do_POST(self):
        self.handle_request("POST")

    def read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= MAX_REQUEST:
            raise ValueError(FAILURE)
        deadline = time.monotonic() + BODY_TIMEOUT
        body = bytearray()
        try:
            while len(body) < length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.request.settimeout(remaining)
                chunk = self.rfile.read1(length - len(body))
                if not chunk:
                    raise ValueError(FAILURE)
                body.extend(chunk)
        finally:
            self.request.settimeout(BODY_TIMEOUT)
        return body.decode()

    def handle_request(self, method):
        service = self.server.service
        is_approval = self.server.is_approval
        case_id = self.path.removeprefix("/approve/")
        read = self.path.removeprefix("/read/")
        operation = "unknown"
        if is_approval and self.path == f"/approve/{case_id}":
            operation = "view" if method == "GET" else "confirm"
        elif not is_approval:
            if method == "GET" and read in HELPER_READS and self.path == f"/read/{read}":
                operation = read
            elif method == "POST" and self.path == "/proposal":
                operation = "proposal"
            elif method == "GET" and self.path in ("/terms", "/settlement", "/result"):
                operation = self.path[1:]
            elif method == "POST" and self.path == "/invoice":
                operation = "invoice"

        def dispatch():
            if operation == "unknown":
                raise ValueError(FAILURE)
            if is_approval:
                if method == "POST":
                    form = parse_qs(self.read_body(), max_num_fields=2, strict_parsing=True)
                    choice = form.get("choice", ["approve"])[0]
                    if choice not in ("approve", "reject"):
                        raise ValueError(FAILURE)
                    result = service.confirm(case_id, form["code"][0], choice == "approve")
                    return f"<p>{html.escape(OUTCOME.get(result['step'], OUTCOME['executed']))}</p>"
                view = service.approval_view(case_id)
                if view["cost_sat"]:
                    cost = (f"<li>수리비 {view['cost_sat']} sat · 받는 사람: 등록된 상대 노드 운영자 · "
                            "확인: 내 노드에서 같은 채널 활성, 상대 연결, 동기화, 채널과 잔액 유지</li>"
                            "<li>순서: 작업을 먼저 실행하고, 고쳐진 채널로 수리비를 묶은 뒤 재검사를 "
                            "통과하면 지급합니다. 통과하지 못하면 지급하지 않고 묶인 돈은 돌아옵니다. "
                            "고친 뒤에도 지급 경로가 없으면 돕는 사람은 받지 못합니다.</li>"
                            + ("" if view["invoice"] else
                               f"<li>{html.escape(NO_INVOICE)}</li>"))
                else:
                    cost = f"<li>직접 수리 비용 {view['cost_sat']} sat</li>"
                return (f"<p>{html.escape(view['display'])}</p><ul>"
                        f"<li>지금: {html.escape(view['before'])}</li>"
                        f"<li>승인 후: {html.escape(view['after'])}</li>"
                        f"<li>되돌리는 법: {html.escape(view['undo'])}</li>"
                        f"{cost}</ul>"
                        f"<p>제안 이유: {html.escape(view['reason'])}</p>"
                        "<p>대화창의 동의는 실행 권한이 아닙니다. 이 화면에서만 승인할 수 있습니다.</p>"
                        '<form method="post"><label>일회용 승인 코드 '
                        '<input name="code" required autocomplete="off"></label>'
                        '<button name="choice" value="approve">이번 한 번 승인</button>'
                        '<button name="choice" value="reject">거절</button></form>')
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                raise PermissionError(FAILURE)
            if operation in ("settlement", "result"):
                # These keep answering for the same token after the case access ended.
                identifier = service.receipt(auth[7:])
                service.audit("helper", operation, "authorized", identifier)
                return getattr(service, operation)(identifier)
            identifier, case = service.authorized(auth[7:])
            service.audit("helper", operation, "authorized", identifier)
            if operation == "proposal":
                return service.propose(identifier, case, json.loads(self.read_body()))
            if operation == "terms":
                return service.terms(identifier)
            if operation == "invoice":
                return service.attach(identifier, json.loads(self.read_body()))
            result = project_read(read, case.lnd.read(read, helper=True), case.key)
            service.active(identifier)
            return result

        try:
            result = service.checked("approval" if is_approval else "helper", operation, dispatch)
            status = 200
        except PermissionError:
            status, result = 403, {"오류": FAILURE}
        except Refused as exc:
            status, result = 400, {"오류": str(exc)}
        except Exception as exc:
            status, result = 400, {"오류": WRITE_GUARD if str(exc) == WRITE_GUARD else FAILURE}
        if is_approval:
            body = ('<!doctype html><html lang="ko"><meta charset="utf-8">'
                    '<title>노드 수리 승인</title><h1>노드 수리 승인</h1>'
                    + (result if isinstance(result, str) else f"<p>{html.escape(result['오류'])}</p>")).encode()
            media = "text/html; charset=utf-8"
        else:
            body = json.dumps(result, ensure_ascii=False).encode()
            media = "application/json; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(body)


def private(path, mode):
    info = path.lstat()
    if not mode(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("실행기 설정과 권한 파일은 운영자만 읽을 수 있어야 합니다.")


def serve(args):
    if os.geteuid() == 0 or args.agent_uid <= 0 or args.agent_uid == os.geteuid():
        raise ValueError("실행기와 에이전트에는 서로 다른 일반 사용자 계정이 필요합니다.")
    state = args.state.resolve(strict=True)
    private(state, stat.S_ISDIR)
    private(args.config, stat.S_ISREG)
    data, lnd, core = config(args.config, owner=True)
    for path in (lnd.admin_mac, core.owner_credential):
        private(path, stat.S_ISREG)
    if not set(macaroon_permissions(lnd.admin_mac.read_bytes())) <= EXECUTOR_PERMISSIONS:
        raise ValueError("실행기에는 지정된 작업 전용 매커룬이 필요합니다.")
    service = Executor(state, lnd, core, data)
    bind = ipaddress.IPv4Address(args.gateway_bind)
    if not bind.is_loopback and not args.gateway_tls:
        raise ValueError("외부 사건 창구에는 TLS 인증서와 키가 필요합니다.")
    with os.fdopen(os.open(state / "executor.lock",
                            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        serve_locked(args, service, bind)


def serve_locked(args, service, bind):
    control_path = service.state / "control.sock"
    if control_path.is_socket():
        control_path.unlink()  # An earlier process died while holding the daemon lock.
    agent_socket = getattr(args, "agent_socket", None)
    with (AgentServer(service, agent_socket, args.agent_uid) if agent_socket else nullcontext(),
          socketserver.UnixStreamServer(str(control_path), Control) as control,
          ThreadingHTTPServer(("127.0.0.1", args.approval_port), Web) as approval,
          ThreadingHTTPServer((str(bind), args.gateway_port), Web) as gateway):
        started = []
        try:
            if args.gateway_tls:
                import ssl
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(*args.gateway_tls)
                gateway.socket = context.wrap_socket(
                    gateway.socket, server_side=True, do_handshake_on_connect=False)
            control.service = approval.service = gateway.service = service
            approval.is_approval, gateway.is_approval = True, False
            for server in (approval, gateway):
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                started.append((server, thread))
            print(json.dumps({"approval_port": approval.server_port,
                              "gateway_port": gateway.server_port}), flush=True)
            control.serve_forever()
        finally:
            for server, thread in started:
                server.shutdown()
                thread.join()
            control_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description="운영자 계정에서만 실행하는 노드 수리 실행기")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--agent-uid", required=True, type=int)
    parser.add_argument("--approval-port", type=int, default=8766)
    parser.add_argument("--gateway-port", type=int, default=8767)
    parser.add_argument("--gateway-bind", default="127.0.0.1")
    parser.add_argument("--gateway-tls", nargs=2, metavar=("CERT", "KEY"))
    parser.add_argument("--agent-socket", type=Path,
                        help="에이전트 계정만 접속할 수 있는 제안·상태 조회 소켓 경로")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        serve(args)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        parser.exit(1, FAILURE + "\n")
    return 0


def control_main():
    parser = argparse.ArgumentParser(description="운영자 소켓에 표준 입력의 JSON 요청을 전달")
    parser.add_argument("socket", type=Path)
    args = parser.parse_args()
    import sys
    try:
        request = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if not 0 < len(request) <= MAX_REQUEST:
            raise ValueError(FAILURE)
        raw = json.dumps(json.loads(request)).encode()
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(30)
            client.connect(str(args.socket))
            client.sendall(raw + b"\n")
            with client.makefile() as response:
                result = json.loads(response.readline())
        print(json.dumps(result, ensure_ascii=False))
        return int("오류" in result)
    except (ValueError, OSError):
        parser.exit(1, FAILURE + "\n")
