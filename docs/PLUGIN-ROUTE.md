# Plugin route contract (2026-12-19)

Note: `SPEC` and `DEMO-CONTRACT` mentioned below are internal design documents that are not part of this repository.

Goal (SPEC W5, U3–U6, P1–P4): from Claude Code, Codex or Gemini CLI a repair goes all the way through proposal, owner approval outside the chat, one execution, verification and, for a paid case, payment. The agent account stays read-only: it can ask, never run. Same rules as the web route: allowed templates only, deny-list in code, approval never in the chat, at most one execution per approval, nothing is called solved before the re-check, the peer public key is never editable, money is released only after verification.

## Surfaces
| Who | Surface | Authentication |
|---|---|---|
| Agent (AI tool, own OS user) | MCP tools in `nrk-mcp` → agent socket of the executor | Unix socket peer uid == `--agent-uid` |
| Owner | `nrk-control` socket (existing), approval web page (existing), in-process calls from `nrk-demo` | owner uid / one-time code / owner cookie |
| Helper | case gateway (existing bearer token) and `nrk helper …` | case token |

## Executor API (Python, also used in-process by `nrk-demo`; existing behaviour and tests stay unchanged)
- `Executor.agent(request: dict) -> dict` — agent operations:
  - `{"op":"propose","template":"enable_core_network"|"reconnect_peer","rationale":str}` → opens an agent case with no LND grant; returns `{"case_id","step":"awaiting_approval","approve_at":"운영자 승인 화면 안내 문장"}`. The agent supplies no parameters; the target of `reconnect_peer` is the registered peer. One open agent case at a time. The fault must be observable now, otherwise the call is refused.
  - `{"op":"status","case_id"}` → the status projection below. No addresses, keys, tokens or codes.
  - `{"op":"request_help","amount_sat":int,"minutes":int}` → records a draft help request (U4). Nothing is shared until the owner decides. Returns `{"case_id","step":"awaiting_share_approval"}`.
- `Executor.overview() -> list[dict]` — every open or recently finished case in the shape of `plugin.cases[]` in the demo contract (Amendment 3). Owner surfaces only.
- `Executor.decide(case_id: str, approve: bool) -> dict` — owner decision without a code (the caller is already owner-authenticated: control socket `{"op":"decide","case_id","approve"}` or an in-process owner page). `decide(..., round=n)` is refused with `STALE` when `n` is not the round of the proposal now pending (`overview()` rows carry `round`; each helper proposal adds one), and the control socket requires `round` to approve a helper-proposed case, so a late or repeated decision cannot approve a proposal the owner has not seen. Approve runs the case once through execution, verification and, when terms exist, payment; reject changes nothing on the nodes. For a draft help request, approve opens the case grant and returns `{"case_id","token"}` to the owner only.
- `Executor.status(case_id) -> dict` — `{"case_id","step","template","verification":{"pass","checked_at","checks":[{"label","before","after","pass"}]},"payout":{"status","amount_sat"},"access_closed":bool,"note":str}`.
- `AgentServer(service, path, uid)` in `nrk.executor` — context manager serving `Executor.agent` on a Unix socket; rejects any peer uid other than `uid`. `nrk-executor --agent-socket PATH` starts it.
- Control socket adds `{"op":"pending"}` (= `overview()`) and `{"op":"decide","case_id","approve","round"?}`; `open` accepts optional `"sats"` and `"verify_seconds"`.

Binding: a helper proposal awaiting the owner's decision cannot be replaced, and no proposal is taken while the case's run is `executing`, `verifying` or `holding`; for a helper case, access is re-checked right before the write, so a revoke after approval stops it. Revoking access once the run has started does not cancel the payment: the case settles by its verification (SPEC P4). The agent socket reads one request within 5 s in total and serves at most 8 connections at once.

Steps: `awaiting_share_approval → sharing → proposed → awaiting_approval → executing → verifying → resolved | unresolved | recovered_before_execution | rejected | expired | failed`, then for a paid case `holding → paid | unpaid`.

Verification (SPEC §3): R1 passes when the network is active and at least one peer is connected; blocks vs headers is reported as its own row and does not decide R1. R2 passes when the same channel is active on the owner's node and the peer is connected. If the fault is already gone before execution the case ends as `recovered_before_execution` with zero executions and zero cost. A lost execution result is re-read, never re-run.

## Templates
`enable_core_network {}` · `reconnect_peer {"peer": pseudonym}` (helper) or `{}` (agent) · `update_peer_address {"address":"host:port"}` (helper only, SPEC W3): keeps the registered public key, connects to the new host:port, and stores the new address as registered only after verification passes and the executor's own ConnectPeer to that address succeeded; otherwise the old address stays (a reconnection by another path does not verify the address).

## Paid case without sharing admin credentials (`nrk/settlement.py`)
Neither side holds the other's node credential. First version: the helper is the operator of the channel counterparty and is paid on that node (SPEC P1).
1. Owner opens the case with `sats` and `verify_seconds`. The executor creates a secret and publishes only its hash in the terms. `GET /terms` on the gateway: `{"sats","payment_hash","criterion","verify_seconds","expires_at"}`.
2. Helper: `nrk helper URL TOKEN invoice --node helper-node.json` creates a hold invoice for that hash on the helper's own LND and posts the payment request: `POST /invoice {"payment_request"}`. The executor decodes it and accepts it only if hash, amount and destination (the registered peer key) match and the expiry leaves room; one invoice per case.
3. Owner approval shows the change, the amount, who is paid, the check and what happens on failure (SPEC P2 warning: money is locked after the work; with no route the helper stays unpaid).
4. After approval: record the baseline (identity, channel set, funds) → execute once → pay the hold invoice with fee limit 0 → wait until the payment is in flight (held) → verify.
5. Verified in time: the executor releases the secret on `GET /settlement` (`{"state":"released","preimage"}`), the helper's `nrk helper … settle` settles its own invoice (it acts only on the payment hash that `invoice` recorded next to the token file, `<token>.payment_hash`), and the executor marks `paid` only when its own payment reports success. Not verified: `{"state":"cancelled"}`, the helper's command cancels the invoice, the executor marks `unpaid` when its payment reports failure. While neither is confirmed the status is `unknown` (shown as 지급 확인 중) and no second payment is ever sent for the case (SPEC P4).
6. `GET /result` on the gateway gives the helper the verification rows, the time checked, the payout status and whether access has ended (SPEC U6). Access (the case macaroon) is revoked when the case ends; `/result` and `/settlement` keep answering for the same token until the executor stops.

`settlement.py` interface:
```python
class Offer:                       # owner side, one per paid case
    def __init__(self, lnd, core, *, sats: int, verify_seconds: int, receiver: str, audit=None): ...
    payment_hash: str              # hex
    status: str                    # none | invoice | held | released | paid | cancelled | unknown
    def terms(self) -> dict
    def attach(self, payment_request: str) -> None      # validates; ValueError otherwise; once
    def baseline(self) -> None
    def hold(self, timeout: float = 15) -> bool          # start the payment; True once in flight
    def finish(self, verified) -> str                    # verified: () -> bool, polled until verify_seconds; returns paid|cancelled|unknown
    def settlement(self) -> dict                         # {"state":"pending|released|cancelled", "preimage"?}
def helper_invoice(lnd, terms: dict) -> str              # helper's own node; returns payment_request
def helper_finish(lnd, payment_hash: str, settlement: dict) -> str   # SETTLED | CANCELED | ACCEPTED
```
The owner check for this remote version is `owner-view-active-synced-preserve-channels-and-balance-v1`: the target channel is active on the owner's node with the peer connected, the owner's LND is synced at Core's height, node identity unchanged, the earlier channel set still present, funds ≥ baseline − sats, and the held HTLC has more than 19 blocks left.

## MCP tools added to `nrk-mcp`
`request_repair(template, rationale)` · `repair_status(case_id)` · `request_help(amount_sat, minutes)`. They need `"agent_socket"` in the agent config; without it they answer that the executor is not connected. Existing five tools stay.
