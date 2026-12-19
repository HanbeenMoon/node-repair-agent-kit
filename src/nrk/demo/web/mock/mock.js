// Isolated, same-origin rehearsal of the Amendment 3 state. No requests to any node or payment API.
// Every value here is invented for layout work and the state carries simulated:true, so the page shows it.
// Query flags: ?fail (verification fails, money refunded), ?plugin (one AI-tool case waiting), ?helper=<case id>.
import { start } from "../app.js";
const key = "nrk-rehearsal-v3";
const q = new URLSearchParams(location.search);
const token = q.get("helper");
const now = () => Date.now() / 1000;
const hex = (n) =>
  Array.from({ length: n }, (_, i) => "0123456789abcdef"[(i * 7 + n * 3 + Math.floor(now() / 60)) % 16]).join("");
const OLD = "127.0.0.1:41233",
  NEW = "127.0.0.1:41871";
function healthyNodes() {
  return {
    core: { network_active: true, peers: 1, blocks: 120, headers: 120, best_hash: hex(64), supplier_blocks: 120, behind: 0 },
    lnd: { synced: true, height: 120, peer_connected: true, registered_address: OLD, version: "0.21.8-beta" },
    channel: { active: true, peer_side_active: true, local_sat: 399000, remote_sat: 100000, point: hex(64) + ":0" },
    payment: { status: null, amount_sat: 3000, reason: null, at: 0 },
    reward: { state: "none", amount_sat: 1000, hash: null },
    access: { state: "none", reads: ["GetInfo", "ListChannels", "PendingChannels"], expires_at: 0 },
  };
}
const initial = () => {
  const nodes = healthyNodes();
  return {
    simulated: true,
    network: "regtest",
    nodes,
    log: [],
    baseline: copy(nodes),
    store: { last_payment: nodes.payment },
    case: null,
    plugin: q.has("plugin")
      ? {
          config_path: "/home/agent/.config/nrk/agent.json",
          cases: [
            {
              id: "p-" + hex(8),
              by: "agent",
              step: "awaiting_approval",
              template: "enable_core_network",
              summary: "비트코인 코어 네트워크 켜기",
              before: "꺼짐",
              after: "켜짐",
              undo: "setnetworkactive false",
              reason: "연결된 노드가 0개이고 네트워크 스위치가 꺼져 있습니다.",
              cost_sat: 0,
              verification: null,
              payout: { status: "none", amount_sat: 0 },
              created_at: now() - 40,
            },
          ],
        }
      : undefined,
  };
};
const copy = (x) => JSON.parse(JSON.stringify(x));
const read = () => JSON.parse(localStorage.getItem(key)) || initial();
const options = [
  {
    id: "address",
    label: "상대 주소 갱신",
    template: "update_peer_address",
    params: { address: NEW },
    note: "공개키를 유지하고 새 주소로 연결합니다.",
  },
];
function snap(n) {
  return {
    network_active: n.core.network_active,
    peers: n.core.peers,
    blocks: n.core.blocks,
    channel_active: n.channel.active,
    peer_connected: n.lnd.peer_connected,
    reward: n.reward.state,
  };
}
function view(s) {
  const n = s.nodes;
  return {
    read_at: now(),
    core: { ...n.core },
    lnd: { ...n.lnd },
    channel: { ...n.channel },
    payment: { ...n.payment },
    reward: { ...n.reward },
    access: { ...n.access },
    log: s.log.slice(-40),
  };
}
async function api(path, data) {
  const s = read();
  let c = s.case;
  const n = s.nodes;
  const human = c?.fault === "peer_moved";
  const log = (node, kind, call, result) => {
    const prev = [...s.log].reverse().find((e) => e.node === node && e.call === call);
    if (kind === "read" && prev?.result === result) return;
    s.log.push({ at: now(), node, kind, call, result });
    s.log = s.log.slice(-40);
  };
  const reads = () => {
    log("core", "read", "getnetworkinfo", `networkactive=${n.core.network_active} · connections=${n.core.peers}`);
    log("core", "read", "getblockchaininfo", `blocks=${n.core.blocks} · supplier=${n.core.supplier_blocks}`);
    log("lnd", "read", "ListPeers", `peer_connected=${n.lnd.peer_connected}`);
    log("lnd", "read", "ListChannels", `active=${n.channel.active}`);
    log("peer", "read", "ListChannels", `active=${n.channel.peer_side_active}`);
  };
  function event(step, text, actor = "system", kind = "info") {
    c.step = step;
    c.timeline.push({ at: Math.floor(now()), actor, text, kind, live: snap(n) });
    if (["resolved", "paid", "failed", "rejected", "expired"].includes(step)) {
      c.after = copy(view(s));
      delete c.after.log;
      if (c.helper) {
        c.helper.access_closed = true;
        if (n.access.state === "active") {
          n.access.state = "revoked";
          log("lnd", "write", "DeleteMacaroonID", "ok · 사건 권한 삭제");
        }
      }
    }
  }
  function save() {
    reads();
    s.store.last_payment = n.payment;
    localStorage.setItem(key, JSON.stringify(s));
    return out();
  }
  function out() {
    const { nodes, log: _, ...rest } = s;
    return { ...rest, node: legacyNode(), live: view(s) };
  }
  function legacyNode() {
    return {
      core: { ok: true, network_active: n.core.network_active, blocks: n.core.blocks, headers: n.core.headers, peers: n.core.peers },
      lnd: { ok: true, synced: n.lnd.synced, height: n.lnd.height },
      channels: { active: n.channel.active ? 1 : 0, inactive: n.channel.active ? 0 : 1, pending: 0 },
    };
  }
  const fail = (status, message) => {
    throw Object.assign(Error(message), { status });
  };
  if (path === "engines")
    return [
      { id: "rules", label: "기본 진단", available: true },
      { id: "codex", label: "Codex", available: true },
      { id: "claude", label: "Claude", available: false },
    ];
  if (c?.helper && ["sharing", "helper_joined", "awaiting_approval"].includes(c.step) && now() >= c.helper.expires_at) {
    n.access.state = "expired";
    event("expired", "초대의 유효 시간이 지났습니다.");
    save();
  }
  if (token) {
    if (c?.id !== token) fail(410, "만료되거나 취소된 초대입니다.");
    const closed = !!c.helper?.access_closed;
    if (path.endsWith("/case")) {
      const result = closed
        ? {
            step: c.step,
            checks: c.verification?.checks || [],
            checked_at: c.verification?.checked_at || 0,
            receipt: { state: n.reward.state, amount_sat: n.reward.amount_sat, hash: n.reward.hash },
            access_closed: true,
          }
        : null;
      return {
        simulated: true,
        id: c.id,
        step: c.step,
        terms: c.terms,
        verification: c.verification,
        payout: c.payout,
        proposal: c.proposal,
        helper: { denied: c.helper?.denied || [], access_closed: closed },
        result,
        ...(closed
          ? {}
          : {
              card: { symptom: "ln.channels_inactive" },
              announcement: "상대 노드 공지 · " + NEW,
              options,
              view: { read_at: now(), synced: n.lnd.synced, height: n.lnd.height, channel_active: n.channel.active },
              access: { state: "active", reads: n.access.reads, expires_at: n.access.expires_at },
            }),
      };
    }
    if (closed) fail(403, "만료되거나 취소된 초대입니다.");
  }
  switch (path.split("/").at(-1)) {
    case "state":
      if (s.case || s.log.length) save();
      return out();
    case "reset":
      localStorage.removeItem(key);
      return api("state");
    case "break":
      if (c) fail(409, "시험 노드를 먼저 초기화하세요.");
      c = s.case = {
        id: "c-" + hex(12),
        fault: data.fault,
        route: null,
        timeline: [],
        diagnosis: null,
        proposal: null,
        verification: null,
        terms: null,
        helper: null,
        payout: { status: "none", amount_sat: 1000, invoice_state: null, refunded: false },
        before: null,
        after: null,
      };
      if (data.fault === "peer_moved") {
        n.lnd.peer_connected = false;
        n.channel.active = false;
        n.channel.peer_side_active = false;
        log("peer", "write", "relay P1 close", "닫힘 · 옛 주소 " + OLD);
      } else {
        n.core.network_active = false;
        n.core.peers = 0;
        log("core", "write", "setnetworkactive false", "ok");
        n.core.supplier_blocks += 3;
        n.core.behind = 3;
        log("core", "write", "generatetoaddress 3 · 공급 노드", "블록 3개 생성");
      }
      reads();
      c.before = copy(view(s));
      delete c.before.log;
      event("detected", data.fault === "peer_moved" ? "사용할 수 있는 결제 채널이 없습니다." : "새 블록을 받지 못했습니다.");
      break;
    case "pay": {
      const ok = n.channel.active;
      n.payment = {
        status: ok ? "ok" : "failed",
        amount_sat: data.amount_sat,
        reason: ok ? null : "결제 채널이 비활성 상태라 손님 결제를 받을 수 없습니다.",
        at: Math.floor(now()),
      };
      log("lnd", "write", "AddInvoice", `${data.amount_sat} sat · OPEN`);
      log("peer", "write", "SendPaymentV2", ok ? "SUCCEEDED" : "FAILED · no route");
      break;
    }
    case "diagnose":
      c.route = human ? "human" : "ai";
      event("diagnosing", "노드에서 확인한 정보만으로 진단합니다.", "ai");
      c.diagnosis = {
        choice: human ? "update_peer_address" : "enable_core_network",
        engine: data.engine,
        can_self_repair: !human,
        observed: human
          ? ["채널 1개 중 활성 0개", "상대 노드 연결 끊김", "등록된 주소로 다시 연결 실패", "마지막 손님 결제 실패"]
          : ["네트워크 스위치 꺼짐", "연결된 노드 0개", "공급 노드보다 3블록 뒤처짐"],
        cause: human
          ? "상대 노드의 접속 주소가 바뀌어 등록된 주소로 연결되지 않습니다."
          : "코어의 네트워크가 꺼져 새 블록을 받지 못합니다.",
        next: human ? "상대 노드 운영자에게 새 주소를 받아야 합니다." : "네트워크를 켜고 공급 노드와 높이를 맞춥니다.",
        why_human: human ? "새 주소는 가게 컴퓨터에 없습니다." : null,
      };
      if (!human)
        c.proposal = {
          template: "enable_core_network",
          summary: "네트워크 켜기",
          before: "꺼짐",
          after: "켜짐",
          undo: "다시 끄기",
          reason: c.diagnosis.cause,
          by: "ai",
        };
      event("diagnosed", c.diagnosis.cause, "ai");
      break;
    case "request-help":
      c.helper = {
        joined: false,
        name: null,
        expires_at: now() + data.minutes * 60,
        url: location.origin + location.pathname + "?helper=" + c.id,
        denied: [],
        access_closed: false,
      };
      n.access = { state: "active", reads: ["GetInfo", "ListChannels", "PendingChannels"], expires_at: c.helper.expires_at };
      log("lnd", "write", "BakeMacaroon", "읽기 3종 · " + data.minutes + "분");
      c.terms = { amount_sat: data.amount_sat, criteria: ["채널 활성", "같은 금액 시험 결제 성공"] };
      c.payout.amount_sat = data.amount_sat;
      event("sharing", "상대 노드 운영자를 초대했습니다.", "owner");
      break;
    case "join":
      c.helper.joined = true;
      c.helper.name = data.name;
      event("helper_joined", "상대 노드 운영자가 참여했습니다.", "helper");
      break;
    case "steal": {
      const result = {
        simulated: true,
        action: data.kind,
        denied: true,
        source: "lnd",
        message: "[simulated] permission denied",
      };
      c.helper.denied.push(result);
      log("lnd", "denied", { send_coins: "SendCoins", close_channel: "CloseChannel", read_invoices: "ListInvoices" }[data.kind], "permission denied");
      event("helper_joined", "LND가 권한 밖 요청을 거절했습니다.", "helper", "denied");
      save();
      return result;
    }
    case "propose":
      c.proposal = {
        template: "update_peer_address",
        summary: "등록된 상대의 주소 갱신",
        before: OLD,
        after: data.params.address,
        undo: "기존 주소로 복원",
        reason: data.reason,
        by: "helper",
      };
      event("proposed", "새 연결 주소를 제안했습니다.", "helper");
      event("awaiting_approval", "운영자 승인을 기다립니다.");
      save();
      return { step: c.step };
    case "approve": {
      const bad = q.has("fail");
      if (human) {
        n.reward = { state: "ACCEPTED", amount_sat: c.terms.amount_sat, hash: hex(64) };
        log("peer", "write", "AddHoldInvoice", c.terms.amount_sat + " sat · OPEN");
        log("lnd", "write", "SendPaymentV2", "IN_FLIGHT · 수리비 잠김");
        c.payout.status = "held";
        c.payout.invoice_state = "ACCEPTED";
        event("executing", "수리비가 잠겼습니다. 승인한 주소로 연결합니다.", "owner", "approved");
        log("lnd", "write", "ConnectPeer", bad ? "실패 · connection refused" : "ok · " + c.proposal.after);
        if (!bad) {
          n.lnd.peer_connected = true;
          n.lnd.registered_address = c.proposal.after;
          n.channel.active = true;
          n.channel.peer_side_active = true;
        }
        event("verifying", "기존 채널과 같은 금액의 새 결제를 확인합니다.");
        const amount = n.payment.amount_sat;
        n.payment = { status: bad ? "failed" : "ok", amount_sat: amount, reason: null, at: Math.floor(now()) };
        log("peer", "write", "SendPaymentV2", bad ? "FAILED" : "SUCCEEDED");
        c.verification = {
          pass: !bad,
          checked_at: Math.floor(now()),
          checks: [
            { label: "채널", before: "비활성", after: bad ? "비활성" : "활성", pass: !bad },
            { label: `${amount} 사토시 시험 결제`, before: "실패", after: bad ? "미확인" : "성공", pass: !bad },
          ],
        };
        n.reward.state = bad ? "CANCELED" : "SETTLED";
        log("peer", "write", bad ? "CancelInvoice" : "SettleInvoice", n.reward.state);
        c.payout.status = bad ? "cancelled" : "paid";
        c.payout.invoice_state = n.reward.state;
        c.payout.refunded = bad;
        if (bad)
          c.failure = {
            reason: "새 주소로 연결했지만 채널이 다시 활성화되지 않았습니다.",
            money: "잠겼던 수리비 1,000 사토시는 취소되어 가게로 돌아왔습니다.",
            next: "등록 주소는 원래대로 두었습니다. 같은 고장으로 다시 열어 다른 제안을 받으세요.",
          };
        event(bad ? "failed" : "paid", bad ? "검증에 실패해 수리비를 취소했습니다." : "검증 후 수리비를 지급했습니다.", "system", bad ? "error" : "ok");
      } else {
        event("awaiting_approval", "네트워크 변경을 검토합니다.", "owner");
        event("executing", "네트워크 켜기를 승인했습니다.", "owner", "approved");
        log("core", "write", "setnetworkactive true", bad ? "error" : "ok");
        if (!bad) {
          n.core.network_active = true;
          n.core.peers = 1;
          n.core.blocks = n.core.supplier_blocks;
          n.core.headers = n.core.blocks;
          n.core.behind = 0;
          n.core.best_hash = hex(63) + "e";
          n.lnd.height = n.core.blocks;
        }
        event("verifying", "블록 공급 노드와 높이 및 블록 해시를 대조합니다.");
        c.verification = {
          pass: !bad,
          checked_at: Math.floor(now()),
          checks: [
            { label: "블록 높이와 해시 일치", before: "120", after: String(n.core.blocks), pass: !bad },
            { label: "연결된 노드", before: "0", after: String(n.core.peers), pass: !bad },
          ],
        };
        if (bad)
          c.failure = {
            reason: "네트워크를 켰지만 공급 노드와 높이가 맞지 않았습니다.",
            money: "AI 수리에는 수리비가 없어 움직인 돈이 없습니다.",
            next: "같은 고장으로 다시 열어 진단부터 다시 하세요.",
          };
        event(bad ? "failed" : "resolved", bad ? "동기화 확인에 실패했습니다." : "새 블록을 받았습니다.", "system", bad ? "error" : "ok");
      }
      break;
    }
    case "reject":
    case "revoke":
      if (c.helper && n.access.state === "active") {
        n.access.state = "revoked";
        log("lnd", "write", "DeleteMacaroonID", "ok · 사건 권한 삭제");
      }
      event("rejected", "운영자가 수리 요청을 취소했습니다.", "owner", "denied");
      break;
    case "reopen": {
      if (!["failed", "rejected", "expired"].includes(c?.step)) fail(409, "현재 단계에서 허용되지 않는 작업입니다.");
      const broken = !n.core.network_active || !n.channel.active;
      if (!broken) fail(409, "노드가 이미 정상입니다.");
      const fault = c.fault;
      n.access.state = "none";
      n.reward = { state: "none", amount_sat: 1000, hash: null };
      c = s.case = {
        id: "c-" + hex(12).split("").reverse().join(""),
        fault,
        route: null,
        timeline: [],
        diagnosis: null,
        proposal: null,
        verification: null,
        terms: null,
        helper: null,
        payout: { status: "none", amount_sat: 1000, invoice_state: null, refunded: false },
        before: copy(view(s)),
        after: null,
      };
      delete c.before.log;
      event("detected", fault === "peer_moved" ? "사용할 수 있는 결제 채널이 없습니다." : "새 블록을 받지 못했습니다.");
      break;
    }
    case "decide": {
      const p = s.plugin?.cases?.find((x) => x.id === data.case_id);
      if (!p || p.step !== "awaiting_approval") fail(409, "현재 단계에서 허용되지 않는 작업입니다.");
      if (!data.approve) p.step = "rejected";
      else {
        log("core", "write", "setnetworkactive true", "ok");
        p.step = "resolved";
        p.verification = {
          pass: true,
          checked_at: Math.floor(now()),
          checks: [{ label: "네트워크 켜짐, 연결 1개 이상", before: "꺼짐 · 0", after: "켜짐 · 1", pass: true }],
        };
      }
      break;
    }
    default:
      fail(404, "지원하지 않는 동작입니다.");
  }
  return save();
}
start(api, token);
