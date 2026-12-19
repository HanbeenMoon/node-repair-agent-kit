import qrcode from "./qr.js";

const $ = (s, root = document) => root.querySelector(s);
const esc = (v) =>
  String(v ?? "—").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const num = (n) =>
  n == null || n === "" || Number.isNaN(Number(n))
    ? "—"
    : Number(n).toLocaleString("ko-KR");
const sat = (n) => (n == null ? "—" : esc(num(n)) + " 사토시");
const hms = (t) =>
  t
    ? new Date(t * 1000).toLocaleTimeString("ko-KR", {
        hour12: false,
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : "—";
const short = (h) =>
  typeof h === "string" && h.length > 16 ? h.slice(0, 8) + "…" + h.slice(-6) : h;
const left = (at) => {
  if (!at) return null;
  const s = Math.max(0, Math.ceil(at - Date.now() / 1000));
  return s ? Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0") + " 남음" : "시간 만료";
};
const btn = (label, act, primary = false, disabled = false) =>
  `<button type="button" data-act="${act}" class="${primary ? "primary" : ""}" ${disabled ? "disabled" : ""}>${label}</button>`;
const row = (...buttons) => `<div class="row">${buttons.join("")}</div>`;
const plain = (value) =>
  typeof value === "string"
    ? value
        .replaceAll("밀린 블록:", "아직 못 받은 거래 기록:")
        .replaceAll(
          "비활성 채널의 상대 연결을 확인해야 합니다.",
          "결제 채널이 끊겨 있어 상대와의 연결을 확인해야 합니다.",
        )
        .replaceAll("블록 높이와 해시 일치", "최신 거래 기록 일치")
        .replaceAll("공개키를", "상대 식별 번호를")
        .replaceAll("사건 카드를 작성하고 ", "")
    : value;
const facts = (entries) =>
  "<dl class=\"facts\">" +
  entries
    .filter(([, v]) => v != null && v !== "")
    .map(([k, v]) => `<div><dt>${esc(plain(k))}</dt><dd>${esc(plain(v))}</dd></div>`)
    .join("") +
  "</dl>";
const title = (t, sub) =>
  `<h2 class="card-title">${esc(t)}</h2>${sub ? `<p class="lede">${esc(sub)}</p>` : ""}`;
const tech = (t) => (t ? `<small class="tech">${esc(t)}</small>` : "");
const actions = {
  send_coins: "돈 보내기",
  close_channel: "결제 채널 닫기",
  read_invoices: "내역 보기",
};
const actionTech = {
  send_coins: "SendCoins",
  close_channel: "CloseChannel",
  read_invoices: "ListInvoices",
};
const STEP_NAME = {
  detected: "고장 감지",
  diagnosing: "원인 찾는 중",
  diagnosed: "진단 완료",
  sharing: "초대 보냄",
  helper_joined: "상대 운영자 참여",
  proposed: "제안 접수",
  awaiting_approval: "가게 주인 승인 대기",
  executing: "실행 중",
  verifying: "확인 중",
  resolved: "복구 확인",
  paid: "지급 완료",
  failed: "실패",
  rejected: "거절됨",
  expired: "만료됨",
  unresolved: "복구 안 됨",
  recovered_before_execution: "실행 전 회복",
  holding: "수리비 잠금",
  unpaid: "미지급",
};
const INVOICE = {
  none: "없음",
  OPEN: "발행됨",
  ACCEPTED: "잠김",
  SETTLED: "지급됨",
  CANCELED: "취소됨",
};
const PAYOUT = {
  none: "없음",
  held: "잠김",
  paid: "지급됨",
  cancelled: "취소됨",
  unknown: "지급 확인 중",
};
const TERMINAL = ["resolved", "paid", "failed", "rejected", "expired"];
function isSimulated(value) {
  return (
    value &&
    typeof value === "object" &&
    (value.simulated === true || Object.values(value).some(isSimulated))
  );
}

/* ---------- live node values ---------- */
const onoff = (v, on = "켜짐", off = "꺼짐") => (v == null ? null : v ? on : off);
const payText = (p) =>
  !p
    ? null
    : p.status === "ok"
      ? "성공 " + num(p.amount_sat)
      : p.status === "failed"
        ? "실패 " + num(p.amount_sat)
        : "기록 없음";
const invoiceText = (r) =>
  !r || r.state == null ? null : r.state === "none" ? "없음" : `${INVOICE[r.state] || r.state} ${r.state}`;
const accessText = (a) =>
  !a ? null : { none: "없음", active: "열림", revoked: "회수됨", expired: "만료됨" }[a.state] || a.state;
const GROUPS = [
  ["core", "비트코인 코어", "Bitcoin Core"],
  ["lnd", "라이트닝 노드", "LND"],
  ["ch", "결제 채널", "channel"],
  ["pay", "결제와 권한", "invoice · macaroon"],
];
const ROWS = [
  { k: "net", g: "core", label: "새 거래 기록 받기", tech: "network_active", rpc: "getnetworkinfo",
    get: (L) => onoff(L?.core?.network_active),
    fb: (s) => onoff(s.node?.core?.network_active) },
  { k: "peers", g: "core", label: "연결된 노드 수", tech: "connections", rpc: "getnetworkinfo",
    get: (L) => (L?.core?.peers == null ? null : num(L.core.peers)),
    fb: (s) => (s.node?.core?.peers == null ? null : num(s.node.core.peers)),
    bad: (v) => v === "0" },
  { k: "blocks", g: "core", label: "블록 높이", tech: "blocks", rpc: "getblockchaininfo",
    get: (L) => (L?.core?.blocks == null ? null : num(L.core.blocks)),
    fb: (s) => (s.node?.core?.blocks == null ? null : num(s.node.core.blocks)),
    sub: (L, s) =>
      L?.core?.supplier_blocks != null
        ? `공급 노드 ${num(L.core.supplier_blocks)} · ${L.core.behind ? num(L.core.behind) + "블록 뒤처짐" : "같음"}`
        : !L && s.node?.core?.headers != null
          ? `알려진 헤더 ${num(s.node.core.headers)}`
          : null },
  { k: "hash", g: "core", label: "최신 블록 해시", tech: "best_hash", rpc: "getbestblockhash",
    get: (L) => short(L?.core?.best_hash) ?? null },
  { k: "synced", g: "lnd", label: "체인 동기화", tech: "synced_to_chain", rpc: "GetInfo",
    get: (L) => onoff(L?.lnd?.synced, "맞음", "뒤처짐"),
    fb: (s) => onoff(s.node?.lnd?.synced, "맞음", "뒤처짐"),
    sub: (L, s) => {
      const h = L ? L.lnd?.height : s.node?.lnd?.height;
      return h == null ? null : "LND 높이 " + num(h);
    } },
  { k: "peer", g: "lnd", label: "상대 노드 연결", tech: "peer_connected", rpc: "ListPeers",
    get: (L) => onoff(L?.lnd?.peer_connected, "연결됨", "끊김") },
  { k: "addr", g: "lnd", label: "등록된 상대 주소", tech: "registered_address", rpc: "registered_peer",
    get: (L) => L?.lnd?.registered_address ?? null },
  { k: "ch", g: "ch", label: "내 쪽 채널", tech: "active", rpc: "ListChannels",
    get: (L) => onoff(L?.channel?.active, "활성", "비활성"),
    fb: (s) =>
      s.node?.channels ? onoff(s.node.channels.active > 0, "활성", "비활성") : null },
  { k: "chpeer", g: "ch", label: "상대 쪽 채널", tech: "peer_side_active", rpc: "ListChannels · 상대 노드",
    get: (L) => onoff(L?.channel?.peer_side_active, "활성", "비활성") },
  { k: "bal", g: "ch", label: "잔액 내 쪽 / 상대 쪽", tech: "local_sat / remote_sat", rpc: "ListChannels",
    get: (L) =>
      L?.channel?.local_sat == null
        ? null
        : num(L.channel.local_sat) + " / " + num(L.channel.remote_sat) },
  { k: "pay", g: "pay", label: "마지막 손님 결제", tech: "payment", rpc: "SendPaymentV2",
    get: (L) => payText(L?.payment), fb: (s) => payText(s.store?.last_payment),
    sub: (L, s) => {
      const p = L?.payment || s.store?.last_payment;
      return p?.at ? hms(p.at) + " 결제" : null;
    } },
  { k: "reward", g: "pay", label: "수리비 인보이스", tech: "invoice state", rpc: "LookupInvoice",
    get: (L) => invoiceText(L?.reward),
    fb: (s) => (s.case?.payout ? PAYOUT[s.case.payout.status] || s.case.payout.status : null),
    sub: (L, s) => {
      const r = L?.reward;
      if (r?.state && r.state !== "none") return num(r.amount_sat) + " 사토시" + (r.hash ? " · " + short(r.hash) : "");
      return null;
    } },
  { k: "access", g: "pay", label: "조력자 접근 권한", tech: "case macaroon", rpc: "BakeMacaroon",
    get: (L) => accessText(L?.access),
    sub: (L) =>
      L?.access?.state === "active"
        ? [left(L.access.expires_at), L.access.reads?.length ? "읽기 " + L.access.reads.length + "종" : null].filter(Boolean).join(" · ")
        : null },
];
const STRIP = {
  core_network_off: ["net", "peers", "blocks", "synced"],
  peer_moved: ["peer", "ch", "pay", "reward"],
  none: ["net", "ch", "pay", "blocks"],
};
const tone = (v) =>
  ["켜짐", "맞음", "연결됨", "활성", "열림"].includes(v) || /^성공|지급됨/.test(v ?? "")
    ? "good"
    : ["꺼짐", "뒤처짐", "끊김", "비활성"].includes(v) || /^실패|취소됨/.test(v ?? "")
      ? "bad"
      : "";
function value(r, s) {
  const L = s.live;
  const v = L ? r.get(L) : r.fb ? r.fb(s) : null;
  return v == null || v === "" ? null : String(v);
}
function snapshotChips(live) {
  if (!live || typeof live !== "object") return "";
  const parts = [
    live.network_active != null && "네트워크 " + onoff(live.network_active),
    live.peers != null && "연결 " + num(live.peers),
    live.blocks != null && "높이 " + num(live.blocks),
    live.channel_active != null && "채널 " + onoff(live.channel_active, "활성", "비활성"),
    live.peer_connected != null && "상대 " + onoff(live.peer_connected, "연결됨", "끊김"),
    live.reward && live.reward !== "none" && "수리비 " + live.reward,
  ].filter(Boolean);
  return parts.length
    ? `<span class="chips">${parts.map((p) => `<span class="${tone(p.split(" ").at(-1))}">${esc(p)}</span>`).join("")}</span>`
    : "";
}

/* ---------- owner: repair sequence ---------- */
const STAGES = [
  ["고장 감지", "detected"],
  ["원인 찾기", "diagnose"],
  ["수리 방법", "proposal"],
  ["승인", "awaiting_approval"],
  ["실행", "executing"],
  ["확인", "verifying"],
  ["지급", "payout"],
];
const ENTRY_STAGE = {
  detected: 0, diagnosing: 1, diagnosed: 1, sharing: 2, helper_joined: 2, proposed: 2,
  awaiting_approval: 3, executing: 4, verifying: 5, resolved: 5, failed: 5, paid: 6,
  rejected: 3, expired: 2,
};
function stageOfEntries(c) {
  // Timeline entries carry `step` when the backend writes it; otherwise infer from actor and kind.
  let approved = false;
  return (c.timeline || []).map((e, i) => {
    if (e.step && ENTRY_STAGE[e.step] != null) return ENTRY_STAGE[e.step];
    if (i === 0) return 0;
    if (e.kind === "approved") {
      approved = true;
      return 4;
    }
    if (e.actor === "ai") return 1;
    if (e.kind === "ok" || e.kind === "error")
      return e.kind === "ok" && c.step === "paid" ? 6 : 5;
    if (e.actor === "helper") return 2;
    if (e.actor === "owner" && e.kind === "denied") return 3;
    if (approved) return 5;
    if (e.actor === "owner") return c.route === "ai" ? 3 : 2;
    return 3;
  });
}
function currentStage(c, review, payment) {
  const s = c.step;
  if (s === "detected")
    return c.fault === "peer_moved" && payment?.status !== "failed" ? 0 : 1;
  if (s === "diagnosed") return review ? 3 : 2;
  if (["sharing", "helper_joined", "proposed"].includes(s)) return 2;
  return {
    diagnosing: 1, awaiting_approval: 3, executing: 4, verifying: 5, resolved: 5,
    failed: 5, paid: 6, rejected: 3, expired: c.proposal ? 3 : 2,
  }[s] ?? 0;
}
function refusal(r) {
  if (!r) return "";
  const denied = r.denied !== false && r.source === "lnd";
  return `<div class="refusal"><p><b class="bad">${esc(actions[r.action] || "요청")} · ${denied ? "거절됨" : "결과 확인 필요"}</b>${denied ? tech("LND 응답 원문 · " + (actionTech[r.action] || "")) : ""}</p><code>${esc(r.message)}</code></div>`;
}
const BEFORE_AFTER = [
  ["새 거래 기록 받기", (x) => onoff(x?.core?.network_active), "getnetworkinfo"],
  ["연결된 노드 수", (x) => (x?.core?.peers == null ? null : num(x.core.peers)), "getnetworkinfo"],
  ["블록 높이 / 공급 노드", (x) => (x?.core?.blocks == null ? null : num(x.core.blocks) + " / " + num(x.core.supplier_blocks)), "getblockchaininfo"],
  ["체인 동기화", (x) => onoff(x?.lnd?.synced, "맞음", "뒤처짐"), "GetInfo"],
  ["상대 노드 연결", (x) => onoff(x?.lnd?.peer_connected, "연결됨", "끊김"), "ListPeers"],
  ["등록된 상대 주소", (x) => x?.lnd?.registered_address ?? null, "registered_peer"],
  ["내 쪽 채널", (x) => onoff(x?.channel?.active, "활성", "비활성"), "ListChannels"],
  ["상대 쪽 채널", (x) => onoff(x?.channel?.peer_side_active, "활성", "비활성"), "ListChannels"],
  ["마지막 손님 결제", (x) => payText(x?.payment), "SendPaymentV2"],
  ["수리비 인보이스", (x) => invoiceText(x?.reward), "LookupInvoice"],
  ["조력자 접근 권한", (x) => accessText(x?.access), "case macaroon"],
];
function beforeAfter(before, after, heads = ["고장 시", "끝난 뒤"]) {
  if (!before || !after) return "";
  const rows = BEFORE_AFTER.map(([label, get, rpc]) => [label, get(before), get(after), rpc]).filter(
    ([, a, b]) => a != null || b != null,
  );
  if (!rows.length) return "";
  return `<h3>노드 값 비교</h3><table class="ba"><thead><tr><th scope="col">항목</th><th scope="col">${heads[0]}</th><th scope="col">${heads[1]}</th></tr></thead><tbody>${rows
    .map(
      ([label, a, b, rpc]) =>
        `<tr class="${a !== b ? "diff" : ""}"><th scope="row">${esc(label)}${tech(rpc)}</th><td class="mono ${tone(a)}">${esc(a)}</td><td class="mono ${tone(b)}">${esc(b)}</td></tr>`,
    )
    .join("")}</tbody></table>`;
}
function checksTable(checks, checkedAt) {
  if (!checks?.length) return "";
  return `<h3>복구 확인${checkedAt ? tech(hms(checkedAt) + " 확인") : ""}</h3><table class="ba"><thead><tr><th scope="col">확인 항목</th><th scope="col">수리 전</th><th scope="col">수리 후</th><th scope="col">결과</th></tr></thead><tbody>${checks
    .map(
      (x) =>
        `<tr><th scope="row">${esc(plain(x.label))}</th><td class="mono">${esc(x.before)}</td><td class="mono">${esc(x.after)}</td><td class="${x.pass ? "good" : "bad"}">${x.pass ? "통과" : "실패"}</td></tr>`,
    )
    .join("")}</tbody></table>`;
}
function payoutBlock(p, phone) {
  if (!p || p.status === "none") return "";
  const state = p.invoice_state;
  const line =
    p.status === "paid"
      ? `${sat(p.amount_sat)} ${phone ? "받았습니다" : "상대 노드로 지급했습니다"}`
      : p.status === "cancelled"
        ? `${sat(p.amount_sat)} 지급을 취소했습니다`
        : p.status === "held"
          ? `${sat(p.amount_sat)} 잠겨 있습니다`
          : PAYOUT[p.status] || p.status;
  return `<div class="payout ${p.status === "paid" ? "good" : p.status === "cancelled" ? "bad" : ""}"><h3>수리비</h3><p class="figure">${line}</p><p>${tech(
    "인보이스 상태 · LookupInvoice",
  )} <span class="mono">${esc(state ? (INVOICE[state] || state) + " " + state : "—")}</span>${p.refunded ? ' · <b>잠긴 돈이 가게로 돌아왔습니다</b>' : ""}</p></div>`;
}
function finish(c, phone) {
  const v = c.verification,
    p = c.payout;
  let message = {
    rejected: "수리 요청을 거절했습니다",
    expired: "초대가 만료됐습니다",
    failed: "수리를 마치지 못했습니다",
    revoked: "초대가 취소됐습니다",
  }[c.step];
  if (v?.pass === false) message = "복구 확인에 실패했습니다";
  if (!message && !["paid", "resolved"].includes(c.step)) return "";
  const f = c.failure;
  return (
    title(
      message || (c.step === "paid" ? "복구를 확인하고 수리비를 지급했습니다" : "복구를 확인했습니다"),
    ) +
    (f
      ? `<dl class="facts failure"><div><dt>무슨 일이 있었나</dt><dd>${esc(f.reason)}</dd></div><div><dt>돈은 어떻게 됐나</dt><dd>${esc(f.money)}</dd></div><div><dt>다음에 할 일</dt><dd>${esc(f.next)}</dd></div></dl>`
      : "") +
    checksTable(v?.checks, v?.checked_at) +
    beforeAfter(c.before, c.after) +
    payoutBlock(p, phone) +
    (phone
      ? ""
      : row(
          ...(["failed", "rejected", "expired"].includes(c.step)
            ? [btn("같은 고장으로 다시 열기", "reopen", true), btn("처음으로", "reset")]
            : [btn("처음으로", "reset", true)]),
        ))
  );
}
function invite(c) {
  const url = new URL(c.helper.url, location.href);
  if (!["http:", "https:"].includes(url.protocol)) return title("초대 주소를 확인해 주세요");
  const qr = qrcode(0, "M");
  qr.addData(url.href);
  qr.make();
  return (
    title(
      "휴대폰으로 상대 노드 운영자를 부르세요",
      "상대 노드 운영자 역할의 사람이 새 접속 주소만 제안할 수 있습니다. 가게 돈은 보낼 수 없습니다.",
    ) +
    `<div class="invite"><div class="qr">${qr.createSvgTag(5, 16)}</div><div><p class="figure" id="clock" aria-live="off"></p>${facts([
      ["수리비", c.terms ? num(c.terms.amount_sat) + " 사토시 · 확인 후 지급" : null],
      ["확인 기준", c.terms?.criteria?.join(" · ")],
    ])}<div class="row"><a class="button" target="_blank" rel="noreferrer" href="${esc(url.href)}">초대 열기</a>${btn("초대 취소", "revoke")}</div></div></div>`
  );
}
function actionCard(c, review, payment) {
  const done = finish(c, false);
  if (done) return done;
  const d = c.diagnosis,
    h = c.helper,
    p = c.proposal;
  if (c.step === "detected" && c.fault === "peer_moved" && payment?.status !== "failed")
    return (
      title("가게에 결제가 도착할까요?", "손님 노드가 3,000 사토시를 보내 봅니다.") +
      row(btn("결제 시험 · 3,000 사토시", "pay", true))
    );
  if (c.step === "detected")
    return (
      title(
        c.fault === "peer_moved" ? "손님 결제가 실패했습니다" : "새 거래 기록이 오지 않습니다",
        "가게 노드에서 지금 값을 읽어 원인을 찾습니다. 오른쪽 값이 진단의 재료입니다.",
      ) + row(btn("원인 찾기", "diagnose", true))
    );
  if (c.step === "diagnosed" && !review && d) {
    const ai = d.can_self_repair;
    const body = facts([
      ["노드에서 본 사실", (d.observed || []).join(" · ")],
      ["추정 원인", d.cause],
      ["다음 단계", d.next],
      ["진단 도구", (d.engine === "rules" ? "기본 규칙" : d.engine) + (d.fallback_reason ? " · " + d.fallback_reason : "")],
    ]);
    if (d.choice === "unknown")
      return title("원인을 확인하지 못했습니다") + body + row(btn("처음으로", "reset", true));
    return (
      title(ai ? "가게에서 바로 고칠 수 있습니다" : "상대의 새 주소가 필요합니다") +
      body +
      row(btn("AI가 고치기", "review", ai, !ai), btn("사람에게 맡기기", "request-help", !ai, ai)) +
      `<p class="note">${ai ? "외부 정보가 필요 없어 주인의 승인만으로 고칠 수 있습니다." : esc(plain(d.why_human) || "AI는 상대의 새 주소를 알 수 없습니다.") + " 수리 성공 시 1,000 사토시를 지급합니다."}</p>`
    );
  }
  if (
    h?.expires_at &&
    ["sharing", "helper_joined", "awaiting_approval"].includes(c.step) &&
    h.expires_at * 1000 <= Date.now()
  )
    return title("초대가 만료됐습니다") + row(btn("처음으로", "reset", true));
  if (c.step === "sharing" && h?.url) return invite(c);
  if (c.step === "helper_joined")
    return (
      title(
        (h?.name || "상대 운영자") + " 님이 참여했습니다",
        "상대 노드 운영자가 새 주소를 제안하면 여기서 검토합니다.",
      ) +
      `<p class="figure" id="clock" aria-live="off"></p>` +
      (h?.denied?.length
        ? `<h3>권한 밖 요청 ${h.denied.length}건 · 모두 LND가 거절</h3>` + refusal(h.denied.at(-1))
        : "") +
      row(btn("초대 취소", "revoke"))
    );
  if (review || ["proposed", "awaiting_approval"].includes(c.step)) {
    if (!p) return title("변경 내용을 가져오고 있습니다…");
    return (
      title("이 변경을 승인할까요?", p.by === "helper" ? "상대 노드 운영자가 제안했습니다." : "AI가 제안했습니다.") +
      `<div class="change"><span class="mono">${esc(p.before)}</span><span aria-hidden="true">→</span><span class="mono now">${esc(p.after)}</span></div>` +
      facts([
        ["무엇을", p.summary],
        ["되돌리는 법", p.undo],
        ["제안 이유", p.reason],
        ["수리비", c.terms ? num(c.terms.amount_sat) + " 사토시 · 확인 통과 후에만 지급" : null],
        ["확인 기준", c.terms?.criteria?.join(" · ")],
      ]) +
      (h?.expires_at && c.route === "human" ? `<p class="figure" id="clock" aria-live="off"></p>` : "") +
      row(btn("승인", "approve", true), btn("거절", "reject"))
    );
  }
  return title(
    {
      diagnosing: "노드 값을 읽어 원인을 찾고 있습니다…",
      executing: "승인한 변경을 노드에 적용하고 있습니다…",
      verifying: "노드 값을 다시 읽어 복구를 확인하고 있습니다…",
    }[c.step] || "상태를 확인하고 있습니다…",
    "오른쪽 노드 실측값과 호출 기록이 실시간으로 바뀝니다.",
  );
}
function idleCard(s) {
  return (
    title(
      "가게 노드를 고장 내 보세요",
      "라이트닝은 비트코인을 빠르게 주고받는 결제망입니다. 아래 버튼은 시험용 노드에 실제 고장을 만듭니다.",
    ) +
    `<div class="faults">
      <div><h3>손님 결제가 안 들어옴</h3><p>결제 채널 상대의 접속 주소가 바뀝니다. 가게는 옛 주소만 압니다.</p>${btn("결제 장애 재현", "peer_moved", true)}</div>
      <div><h3>새 거래 기록이 안 옴</h3><p>가게 비트코인 코어의 네트워크를 끄고 공급 노드가 블록을 더 만듭니다.</p>${btn("거래 기록 수신 장애 재현", "core_network_off")}</div>
    </div>` +
    row(btn("정상 결제 시험 · 3,000 사토시", "pay")) +
    ((s.live?.payment || s.store?.last_payment)?.status
      ? `<p class="note">마지막 손님 결제 · ${esc(payText(s.live?.payment || s.store.last_payment))} 사토시</p>`
      : "")
  );
}
function flow(s, review) {
  const c = s.case;
  if (!c)
    return `<header class="case-head"><h1>가게 노드</h1><p><span>고장 없음</span><span class="mono">${esc(s.network)}</span></p></header><section class="card current">${idleCard(s)}</section>`;
  const stageOf = stageOfEntries(c);
  const terminal = TERMINAL.includes(c.step);
  const cur = currentStage(c, review, s.store?.last_payment);
  const stopped = ["failed", "rejected", "expired"].includes(c.step);
  const faultName = c.fault === "core_network_off" ? "거래 기록 수신 장애" : "라이트닝 결제 장애";
  const route = { ai: "AI 수리", human: "사람 수리 · 상대 노드 운영자" }[c.route] || "수리 경로 미정";
  const items = STAGES.map(([name, techName], i) => {
    const entries = (c.timeline || []).filter((_, j) => stageOf[j] === i);
    const last = entries.at(-1);
    const skipped = i === 6 && c.route === "ai";
    let status = i < cur ? "done" : i === cur ? (terminal ? (stopped ? "stopped" : "done") : "current") : "todo";
    if (skipped) status = "skip";
    const open = i === cur;
    const mark = { done: "완료", current: "진행 중", todo: terminal ? "진행 안 함" : "대기", stopped: "멈춤", skip: "해당 없음" }[status];
    const line = last
      ? `<span class="when mono">${hms(last.at)}</span><span class="what">${esc(plain(last.text))}</span>${snapshotChips(last.live)}`
      : skipped
        ? `<span class="what">AI 수리에는 수리비가 없습니다</span>`
        : i === 2 && c.proposal && i <= cur
          ? `<span class="what">${esc(c.proposal.summary)}</span><span class="mono">${esc(c.proposal.before)} → ${esc(c.proposal.after)}</span>`
          : "";
    return `<li class="step ${status}${open ? " open" : ""}" ${open ? 'aria-current="step"' : ""}>
      <div class="step-head"><span class="dot" aria-hidden="true"></span><b>${name}</b>${tech(techName)}<span class="state">${mark}</span></div>
      ${line && !open ? `<div class="step-line">${line}</div>` : ""}
      ${open ? `<div class="card current">${line ? `<div class="step-line inline">${line}</div>` : ""}${actionCard(c, review, s.store?.last_payment)}</div>` : ""}
    </li>`;
  }).join("");
  const events = c.timeline || [];
  const history = events.length
    ? `<details class="history"><summary>전체 진행 기록 ${events.length}건</summary><ol>${events
        .map(
          (e) =>
            `<li class="${esc(e.kind)}"><span class="mono">${hms(e.at)}</span><span>${esc({ ai: "AI", owner: "주인", helper: "상대 운영자", system: "시스템" }[e.actor] || e.actor)}</span><span>${esc(plain(e.text))}</span>${snapshotChips(e.live)}</li>`,
        )
        .join("")}</ol></details>`
    : "";
  const trail =
    c.diagnosis && c.step === "diagnosed"
      ? `${c.diagnosis.engine === "rules" ? "기본 규칙으로 진단" : "진단 도구 · " + esc(c.diagnosis.engine)}`
      : "";
  return `<header class="case-head"><h1>${faultName}</h1><p><span>${route}</span><span class="mono">${esc(c.id)}</span><span class="mono">${esc(c.step)}</span>${trail ? `<span>${trail}</span>` : ""}</p></header>
    <ol class="steps">${items}</ol>${history}`;
}
function pluginCards(s) {
  const cases = s.plugin?.cases;
  if (!Array.isArray(cases) || !cases.length) return "";
  return `<section class="plugin" aria-label="AI 도구에서 온 수리 요청"><h2>AI 도구에서 온 수리 요청 ${tech(s.plugin.config_path ? "nrk-mcp · " + s.plugin.config_path : "nrk-mcp")}</h2>${cases
    .map((p, i) => {
      const waiting = p.step === "awaiting_approval";
      return `<article class="card pcase"><header><b>${esc(p.summary || p.template)}</b><span class="mono">${esc(p.template)}</span><span class="pill ${waiting ? "warn" : ["resolved", "paid", "recovered_before_execution"].includes(p.step) ? "good" : ["failed", "unresolved", "unpaid", "rejected", "expired"].includes(p.step) ? "bad" : ""}">${esc(STEP_NAME[p.step] || p.step)}</span></header>
        <div class="change"><span class="mono">${esc(p.before)}</span><span aria-hidden="true">→</span><span class="mono now">${esc(p.after)}</span></div>
        ${facts([
          ["요청한 쪽", { agent: "AI 도구 (읽기 전용 계정)", helper: "상대 노드 운영자" }[p.by] || p.by],
          ["이유", p.reason],
          ["되돌리는 법", p.undo],
          ["비용", p.cost_sat ? num(p.cost_sat) + " 사토시" : "0 사토시"],
          ["수리비", p.payout && p.payout.status !== "none" ? (PAYOUT[p.payout.status] || p.payout.status) + " · " + num(p.payout.amount_sat) + " 사토시" : null],
          ["요청 시각", p.created_at ? hms(p.created_at) : null],
        ])}
        ${checksTable(p.verification?.checks, p.verification?.checked_at)}
        ${waiting ? row(btn("승인", "plugin-yes-" + i, true), btn("거절", "plugin-no-" + i)) : ""}
      </article>`;
    })
    .join("")}</section>`;
}

/* ---------- helper (phone) ---------- */
function helperView(c) {
  const v = c.view;
  const a = c.access;
  const viewRows = [
    ["체인 동기화", onoff(v?.synced, "맞음", "뒤처짐"), "GetInfo"],
    ["블록 높이", v?.height == null ? null : num(v.height), "GetInfo"],
    ["가게 쪽 채널", onoff(v?.channel_active, "활성", "비활성"), "ListChannels"],
  ];
  return `<section class="card"><h2>지금 보이는 가게 노드 ${tech("초대 권한으로 읽음")}</h2>
    <dl class="meter">${viewRows
      .map(([k, val, rpc]) => `<div><dt>${k}${tech(rpc)}</dt><dd class="mono ${tone(val)}">${esc(val)}</dd></div>`)
      .join("")}</dl>
    <p class="note">${v?.read_at ? `<span data-read-at="${esc(v.read_at)}" class="fresh"></span>` : "읽은 시각 —"}</p>
    <h3>받은 권한</h3>
    <p>${a?.reads?.length ? a.reads.map((r) => `<span class="mono pill">${esc(r)}</span>`).join(" ") : "읽기 전용 · —"}</p>
    <p class="note">${a ? (a.state === "active" ? "권한 열림" : "권한 끝남") : "권한 상태 —"}${a?.expires_at && a.state === "active" ? ` · <span id="hclock" data-until="${esc(a.expires_at)}">${esc(left(a.expires_at))}</span>` : ""}</p></section>`;
}
function helperResult(c) {
  const r = c.result;
  if (!r) return finish(c, true);
  const receipt = r.receipt;
  return (
    title(
      { paid: "수리를 확인했고 수리비를 받았습니다", failed: "수리를 확인하지 못했습니다", rejected: "가게 주인이 수리 요청을 취소했습니다", expired: "초대 시간이 끝났습니다", resolved: "복구를 확인했습니다" }[r.step] ||
        STEP_NAME[r.step] ||
        "결과",
    ) +
    checksTable(r.checks, r.checked_at) +
    `<div class="payout ${receipt?.state === "SETTLED" ? "good" : receipt?.state === "CANCELED" ? "bad" : ""}"><h3>내 노드의 수리비 인보이스 ${tech("받는 쪽 LND가 보고한 상태")}</h3><p class="figure"><span class="mono">${esc(receipt?.state)}</span> ${esc(INVOICE[receipt?.state] || "")}</p><p>${sat(receipt?.amount_sat)}${receipt?.hash ? ` · <span class="mono">${esc(short(receipt.hash))}</span>` : ""}</p></div>` +
    `<p class="closed">${r.access_closed ? "가게 노드에 대한 접근 권한이 끝났습니다. 이 페이지는 결과만 보여 줍니다." : "접근 권한 정리를 기다립니다."}</p>`
  );
}
function helper(c, last) {
  const role = `<p class="role">상대 노드 운영자 역할 ${tech("channel peer")}</p>`;
  if (c.result || c.access?.state === "closed" || c.helper?.access_closed)
    return role + `<section class="card current">${helperResult(c)}</section>`;
  const done = finish(c, true);
  if (done) return role + `<section class="card current">${done}</section>`;
  const terms = c.terms
    ? `<p class="terms">수리가 확인되면 상대 노드로 <b>${sat(c.terms.amount_sat)}</b>${c.terms.criteria?.length ? `<span>확인 기준 · ${esc(c.terms.criteria.join(" · "))}</span>` : ""}</p>`
    : "";
  const story =
    "<p>이 가게와 결제 채널로 이어진 상대 노드를 당신이 운영합니다. 당신 노드의 접속 주소가 바뀌었고, 가게 노드는 옛 주소만 알고 있어 손님 결제를 받지 못합니다. 새 주소를 아는 사람은 당신입니다.</p>";
  if (c.step === "sharing")
    return (
      role +
      `<section class="card current">${title("가게 결제 복구를 도와주세요")}${story}${terms}<p class="note">사토시는 비트코인의 가장 작은 단위입니다.</p>
      <form><label>별명<input required name="name" maxlength="24" autocomplete="off" placeholder="화면에 표시할 이름"></label><button class="primary">참여하기</button></form></section>`
    );
  if (c.step !== "helper_joined")
    return (
      role +
      `<section class="card current">${title(
        { executing: "가게 노드가 새 주소로 연결하고 있습니다", verifying: "가게 노드가 복구를 확인하고 있습니다" }[c.step] ||
          "가게 주인의 승인을 기다립니다",
      )}<p class="stepline">지금 단계 · <b>${esc(STEP_NAME[c.step] || c.step)}</b> ${tech(c.step)}</p>${c.proposal?.after ? `<p>제안한 주소 · <span class="mono">${esc(c.proposal.after)}</span></p>` : ""}${terms}</section>` +
      helperView(c)
    );
  return (
    role +
    `<section class="card current">${title("가게 결제 복구")}${story}${terms}</section>` +
    helperView(c) +
    `<section class="card"><h2>권한 밖 요청 해 보기</h2><p class="note">받은 초대 권한으로 가게 돈을 움직일 수 있는지 직접 시험하세요. 거절 문구는 LND가 돌려준 그대로입니다.</p>` +
    row(...Object.entries(actions).map(([k, v]) => btn(v, k))) +
    refusal(last || c.helper?.denied?.at(-1)) +
    `</section><section class="card"><h2>수리 제안</h2>` +
    (c.announcement
      ? `<p>당신 노드가 공지한 새 주소 ${tech("상대 노드 공지")}<br><span class="mono addr">${esc(c.announcement.replace(/^상대 노드 공지\s*·\s*/, ""))}</span></p>`
      : "") +
    (c.options || [])
      .map(
        (o, i) =>
          `<button type="button" class="option" data-act="option-${i}">${esc(o.label)}<small>${esc(plain(o.note || ""))}</small></button>`,
      )
      .join("") +
    "</section>"
  );
}

/* ---------- transport ---------- */
async function request(path, data) {
  const res = await fetch("/api/" + path, {
    cache: "no-store",
    signal: AbortSignal.timeout(data ? 90000 : 12000),
    ...(data
      ? {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(data),
        }
      : {}),
  });
  const result = await res.json().catch(() => null);
  if (!res.ok)
    throw Object.assign(new Error(result?.detail || result?.message || "요청을 처리할 수 없습니다."), {
      status: res.status,
    });
  return result;
}

/* ---------- live panel (owner) ---------- */
function livePanel() {
  const groups = GROUPS.map(
    ([g, name, techName]) =>
      `<div class="lgroup" data-g="${g}"><h3>${name}${tech(techName)}</h3>${ROWS.filter((r) => r.g === g)
        .map(
          (r) => `<div class="lrow" data-k="${r.k}"><div class="lname"><span>${r.label}</span><small class="tech">${r.tech} · ${r.rpc}</small></div><div class="lval"><b class="v mono">—</b><small class="sub"></small></div></div>`,
        )
        .join("")}</div>`,
  ).join("");
  return `<div class="live-head"><h2>노드 실측값</h2><span class="fresh" id="fresh">읽은 시각 —</span></div>
    <div class="strip" id="strip"></div>
    <button type="button" class="expand" id="expand" aria-expanded="false" aria-controls="full">전체 실측값과 호출 기록 보기</button>
    <div class="full" id="full"><div class="rows">${groups}</div>
    <div class="logbox"><div class="loghead"><h3>노드 호출 기록 ${tech("최근 40건 · 아래가 최신")}</h3></div>
    <ol class="log" id="log" tabindex="0" aria-label="노드 호출 기록"></ol></div></div>`;
}

export function start(api = request, token = location.pathname.match(/^\/h\/([^/]+)/)?.[1]) {
  const phone = !!token,
    base = phone ? "h/" + encodeURIComponent(token) + "/" : "";
  document.body.classList.toggle("phone", phone);
  const flowEl = $("#flow"),
    liveEl = $("#live"),
    pluginEl = $("#plugin");
  let state,
    previous,
    flowKey,
    busy = false,
    review = false,
    last,
    serial = 0,
    terminal = false,
    offline = false,
    shown = {},
    logKey = "";
  const error = (message) => {
    $("#error").textContent = message;
    $("#error").hidden = !message;
  };
  if (!phone) {
    liveEl.hidden = false;
    liveEl.innerHTML = livePanel();
    $("#expand").addEventListener("click", () => {
      const open = !liveEl.classList.contains("expanded");
      liveEl.classList.toggle("expanded", open);
      $("#expand").setAttribute("aria-expanded", open);
      $("#expand").textContent = open ? "간단히 보기" : "전체 실측값과 호출 기록 보기";
    });
  } else liveEl.hidden = true;
  function clock() {
    for (const el of document.querySelectorAll("[data-read-at]")) {
      const age = Math.max(0, Date.now() / 1000 - Number(el.dataset.readAt));
      el.textContent = age < 60 ? `${age < 1.5 ? "방금 읽음 · " : ""}${age.toFixed(1)}초 전 읽음` : hms(Number(el.dataset.readAt)) + " 읽음";
      el.classList.toggle("stale", age > 5);
    }
    if ($("#hclock")) $("#hclock").textContent = left(Number($("#hclock").dataset.until));
    if (!phone && state?.live?.access?.state === "active") {
      const sub = $('.lrow[data-k="access"] .sub');
      const r = ROWS.find((x) => x.k === "access");
      if (sub) sub.textContent = r.sub(state.live, state) || "";
    }
    if (phone || !state?.case?.helper?.expires_at) return;
    if (!$("#clock") && !["helper_joined", "awaiting_approval"].includes(state.case.step)) return;
    const l = left(state.case.helper.expires_at);
    if ($("#clock")) $("#clock").textContent = "초대 " + l;
    if (l === "시간 만료" && !$("[data-act=reset]") && !busy) drawFlow(true);
  }
  function drawLive() {
    if (phone) return;
    const s = state;
    const L = s.live;
    const fresh = $("#fresh");
    if (L?.read_at) {
      fresh.dataset.readAt = L.read_at;
    } else {
      delete fresh.dataset.readAt;
      fresh.textContent = L ? "읽은 시각 —" : "노드 값 · /api/state";
      fresh.classList.remove("stale");
    }
    const before = s.case?.before;
    const values = {};
    for (const r of ROWS) {
      const el = liveEl.querySelector(`.lrow[data-k="${r.k}"]`);
      const v = value(r, s);
      values[r.k] = v;
      const vEl = $(".v", el);
      if (vEl.textContent !== (v ?? "—")) {
        vEl.textContent = v ?? "—";
        if (r.k in shown && shown[r.k] !== v) {
          el.classList.remove("flash");
          void el.offsetWidth;
          el.classList.add("flash");
        }
      }
      shown[r.k] = v;
      vEl.className = "v mono " + (r.bad?.(v) ? "bad" : tone(v));
      const detail = r.sub ? r.sub(L, s) || "" : "";
      const b = before ? r.get(before) : null;
      const changed = b != null && v != null && String(b) !== v && r.k !== "access";
      const subEl = $(".sub", el);
      subEl.innerHTML =
        (changed ? `<span class="was">고장 시 <span class="mono">${esc(b)}</span></span>` : "") +
        (changed && detail ? " · " : "") +
        esc(detail || "");
      subEl.title = subEl.textContent;
      el.classList.toggle("changed", changed);
      el.classList.toggle("missing", v == null);
    }
    liveEl.dataset.fault = s.case?.fault || "";
    const keys = STRIP[s.case?.fault] || STRIP.none;
    $("#strip").innerHTML = keys
      .map((k) => {
        const r = ROWS.find((x) => x.k === k);
        const shown = k === "reward" && values[k] ? values[k].split(" ")[0] : values[k];
        return `<div><small>${r.label}</small><b class="mono ${r.bad?.(values[k]) ? "bad" : tone(values[k])}">${esc(shown)}</b></div>`;
      })
      .join("");
    const log = Array.isArray(L?.log) ? L.log : null;
    const key = log ? log.length + JSON.stringify(log.at(-1) || "") : "none";
    if (key !== logKey) {
      logKey = key;
      const box = $("#log");
      const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
      box.innerHTML = log
        ? log.length
          ? log
              .map(
                (e) =>
                  `<li class="${esc(e.kind)}"><span class="t">${hms(e.at)}</span><span class="n">${esc({ core: "코어", lnd: "가게 LND", peer: "상대 LND" }[e.node] || e.node)}</span><span class="k">${esc({ read: "읽기", write: "쓰기", denied: "거절" }[e.kind] || e.kind)}</span><span class="c">${esc(e.call)}</span><span class="r">${esc(e.result)}</span></li>`,
              )
              .join("")
          : `<li class="empty">아직 기록된 호출이 없습니다.</li>`
        : `<li class="empty">이 서버는 호출 기록을 보내지 않습니다. 위 값은 /api/state의 node 값입니다.</li>`;
      if (atEnd || !box.dataset.seen) box.scrollTop = box.scrollHeight;
      box.dataset.seen = "1";
    }
  }
  function drawFlow(force = false) {
    const s = state;
    const { live, baseline, ...rest } = s;
    const key = JSON.stringify(rest) + review + busy;
    if (!force && key === flowKey) return;
    flowKey = key;
    const focused = document.activeElement?.dataset?.act;
    const open = $("details.history")?.open;
    const name = $("input")?.value;
    flowEl.innerHTML = phone ? helper(s, last) : flow(s, review);
    if (!phone) pluginEl.innerHTML = pluginCards(s);
    if (name && $("input")) $("input").value = name;
    if (open && $("details.history")) $("details.history").open = true;
    if (focused) document.querySelector(`[data-act="${focused}"]`)?.focus({ preventScroll: true });
  }
  function draw() {
    drawFlow();
    drawLive();
    $("#sim").hidden = !isSimulated(state) && !last?.simulated;
    clock();
    lock();
  }
  function lock() {
    flowEl.inert = busy || offline;
    pluginEl.inert = busy || offline;
    flowEl.setAttribute("aria-busy", busy);
    $("#engine").disabled = busy || !!state?.case?.diagnosis;
  }
  function accept(s) {
    if (!s) return;
    serial++;
    if (offline) {
      offline = false;
      error("");
      lock();
    }
    const key = JSON.stringify(s);
    if (key === previous) return;
    if (s.case?.step !== "diagnosed") review = false;
    state = s;
    previous = key;
    draw();
  }
  async function refresh() {
    const id = ++serial;
    try {
      const s = await api(base + (phone ? "case" : "state"));
      if (id === serial) accept(s);
    } catch (e) {
      if (id !== serial) return;
      if (phone && [403, 404, 410].includes(e.status)) {
        terminal = true;
        error("");
        flowEl.innerHTML = `<p class="role">상대 노드 운영자 역할</p><section class="card current">${title("초대가 만료되거나 취소됐습니다", "가게 노드에 대한 접근 권한이 없습니다. 새 초대를 받으면 다시 참여할 수 있습니다.")}</section>`;
        return;
      }
      offline = true;
      lock();
      error(
        !phone && [401, 403].includes(e.status)
          ? "시작할 때 발급받은 주인 링크로 접속하세요."
          : "연결이 끊겼습니다. 자동으로 다시 연결합니다…",
      );
    }
  }
  async function act(a, data = {}) {
    if (busy || offline) return;
    error("");
    if (a === "review") {
      review = true;
      drawFlow(true);
      return;
    }
    busy = true;
    lock();
    const current = document.querySelector('[data-act="' + a + '"]');
    if (current) current.textContent = a === "reset" ? "시험 환경 준비 중…" : "처리 중…";
    try {
      if (phone) {
        if (actions[a]) {
          last = { ...(await api(base + "steal", { kind: a })), action: a };
          drawFlow(true);
        } else if (a === "join") await api(base + "join", data);
        else {
          const o = state.options[Number(a.split("-")[1])];
          await api(base + "propose", {
            template: o.template,
            params: o.params,
            reason: o.note || o.label,
          });
        }
      } else if (["peer_moved", "core_network_off"].includes(a)) {
        accept(await api("lab/break", { fault: a }));
        if (a === "peer_moved" && state?.store?.last_payment?.status !== "failed")
          accept(await api("store/pay", { amount_sat: 3000 }));
      } else if (a === "reset") await api("lab/reset", {});
      else if (a === "pay") accept(await api("store/pay", { amount_sat: 3000 }));
      else if (a.startsWith("plugin-")) {
        const [, yes, i] = a.split("-");
        const p = state.plugin.cases[Number(i)];
        const r = await api("plugin/decide", {
          case_id: p.id,
          approve: yes === "yes",
          ...(Number.isInteger(p.round) ? { round: p.round } : {}),
        });
        if (r && typeof r === "object" && "network" in r) accept(r);
      } else
        accept(
          await api(
            "case/" + a,
            a === "diagnose"
              ? { engine: $("#engine").value || "rules" }
              : a === "request-help"
                ? { amount_sat: 1000, minutes: 5 }
                : {},
          ),
        );
    } catch (e) {
      error(e.message);
    } finally {
      await refresh();
      busy = false;
      if (state && !terminal) drawFlow(true);
      lock();
    }
  }
  const click = (e) => {
    const b = e.target.closest("[data-act]");
    if (b && !b.disabled) act(b.dataset.act);
  };
  flowEl.addEventListener("click", click);
  pluginEl.addEventListener("click", click);
  flowEl.addEventListener("submit", (e) => {
    e.preventDefault();
    const name = String(new FormData(e.target).get("name") || "").trim();
    if (name) act("join", { name });
    else error("별명을 입력하세요.");
  });
  if (!phone) {
    api("engines")
      .then((list) => {
        for (const e of list) {
          const o = new Option(e.label + (e.available ? "" : " · 연결 필요"), e.id);
          o.disabled = !e.available;
          $("#engine").add(o);
        }
        $("#picker").hidden = false;
      })
      .catch(() => error("진단 도구 목록을 불러오지 못해 기본 진단을 사용합니다."));
  }
  refresh();
  if (api === request && !phone) {
    const stream = new EventSource("/api/events");
    stream.onmessage = (e) => accept(JSON.parse(e.data));
    stream.onerror = () => {
      if (!busy) refresh();
    };
  } else if (api !== request) window.addEventListener("storage", refresh);
  setInterval(clock, 250);
  async function poll() {
    if (!busy && !terminal) await refresh();
    if (!terminal) setTimeout(poll, phone || api !== request ? 1000 : 5000);
  }
  setTimeout(poll, 1500);
}
if (!document.querySelector('script[src$="mock.js"]')) start();
