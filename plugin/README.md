# 시험용 노드를 IDE에서 진단하기

Python 3.11 이상과 읽기 전용 에이전트 계정이 필요합니다. [설정 안내](../README.md)에 따라 발급한 에이전트 전용 설정을 사용하세요. 실행기 설정, 관리자 매커룬, 승인 링크는 IDE에 넣지 않습니다. 이 설치기는 노드를 만들거나 데모의 운영자 세션에 연결하지 않습니다.

저장소 루트에서 다음과 같이 실행합니다. IDE도 같은 환경에서 시작해야 합니다. 이미 설치한 경우 첫 줄은 생략합니다.

```sh
uv sync
export PATH="$PWD/.venv/bin:$PATH"
export NRK_CONFIG="/absolute/path/to/agent.json"
nrk --config "$NRK_CONFIG" playbooks
plugin/install.sh install --for codex --dry-run
plugin/install.sh install --for codex
```

| 대상 | 설치 위치와 사용법 | 공식 형식 |
|---|---|---|
| claude | `~/.local/share/nrk/claude/`에 플러그인을 설치합니다. `claude --plugin-dir "$HOME/.local/share/nrk/claude"`로 시작해 `/node-repair-kit:nrk-node-repair`를 호출합니다. | [Claude Code manifest](https://code.claude.com/docs/en/plugins/manifest-reference) |
| codex | `$CODEX_HOME/config.toml`(기본 `~/.codex/config.toml`)에 nrk 서버를 추가하고 `~/.agents/skills/nrk-node-repair/SKILL.md`를 설치합니다. 다시 시작해 `$nrk-node-repair`를 호출합니다. | [Skills](https://developers.openai.com/codex/skills/) · [MCP](https://developers.openai.com/codex/mcp/) |
| gemini | `~/.gemini/extensions/node-repair-kit/`에 확장과 스킬을 설치합니다. 다시 시작한 후 `/mcp`에서 연결을 확인합니다. | [Gemini CLI extension](https://geminicli.com/docs/extensions/reference/) |
| cursor | `~/.cursor/mcp.json`에 nrk 서버를 병합합니다. 다른 IDE에서는 [mcp.json](mcp.json)의 환경 변수 표기를 해당 클라이언트에 맞추세요. | [Cursor MCP](https://cursor.com/docs/context/mcp) |

“시험용 노드를 진단하고 승인할 변경이나 상대 운영자에게 보낼 사건 카드를 보여 줘”라고 요청하세요. MCP는 조회와 요청만 합니다. 실행은 운영자 계정의 실행기가 합니다. 별도 노드를 연결했다면 데모 페이지에 같은 사건이 자동으로 생기지 않습니다.

## 대화창에서 수리 요청하기

운영자 계정에서 실행기를 에이전트 소켓과 함께 시작합니다. 소켓은 `--agent-uid`로 지정한 계정만 접속할 수 있습니다.

```sh
nrk-executor --config executor.json --state /운영자전용/state --agent-uid 1001 --agent-socket /run/nrk/agent.sock
```

에이전트 설정(`NRK_CONFIG`가 가리키는 JSON)에 `"agent_socket": "/run/nrk/agent.sock"`을 추가합니다. 없으면 아래 세 도구는 “실행기가 연결되지 않았습니다”라고 답하고 진단 도구만 동작합니다.

| 도구 | 하는 일 |
|---|---|
| `request_repair(template, rationale)` | `enable_core_network` 또는 `reconnect_peer`만 승인 대기로 올립니다. 인자는 받지 않고 대상은 등록된 상대입니다. 장애가 지금 관측되지 않으면 거절합니다. 에이전트 사건은 한 번에 하나이며 10분 뒤 만료됩니다. |
| `repair_status(case_id)` | 단계와 재검사 항목(전·후·통과·확인 시각)을 돌려줍니다. 주소, 키, 토큰, 코드는 담지 않습니다. |
| `request_help(amount_sat, minutes)` | 도움 요청 초안만 만듭니다. 운영자가 승인하기 전에는 아무것도 공유하지 않으며 초대 링크는 운영자에게만 갑니다. |

`repair_status`의 단계는 직접 수리에서 `awaiting_approval → executing → verifying →
resolved | unresolved`로, 도움 요청에서 `awaiting_share_approval → sharing → proposed →
awaiting_approval → executing → verifying → holding → paid | unpaid`로 바뀝니다. 지급 상태는
`none`, `held`, `paid`, `cancelled`, `unknown`(지급 확인 중) 가운데 하나입니다. 토큰은
어느 단계에서도 담지 않습니다.

### 도움 요청부터 지급까지

1. 에이전트가 `request_help(amount_sat, minutes)`로 초안을 만듭니다.
2. 운영자가 `decide`로 승인하면 사건과 토큰이 운영자에게만 돌아갑니다. 운영자는 토큰을
   상대 노드 운영자(돕는 사람)에게 직접 전달합니다.
3. 돕는 사람은 `nrk helper URL 토큰파일 terms`로 조건을 읽고, `propose`로 제안을 올리고
   (예: `update_peer_address`와 `{"address":"호스트:포트"}`), `invoice --node`로 자기 노드의
   홀드 인보이스를 붙입니다. 이 노드 설정에는 인보이스 전용 매커룬만 넣습니다.
4. 운영자가 바뀌는 내용, 금액, 받는 사람, 확인 기준을 보고 `decide`로 승인합니다.
   인보이스가 없으면 승인할 수 없습니다.
5. 실행기는 작업을 한 번 실행하고, 재검사를 통과한 뒤 고쳐진 채널로 수리비를 묶고, 다시
   확인해 통과하면 비밀값을 공개합니다. 돕는 사람의 `settle --node`가 자기 인보이스를
   정산하면 `paid`가 됩니다. 통과하지 못하면 아무것도 보내지 않거나 묶인 돈이 돌아옵니다.
6. 사건이 끝나면 사건 매커룬을 폐기합니다. 돕는 사람은 `result`로 재검사 항목과 지급
   상태를 확인합니다.

실제 실행 기록은 [M3 실행 기록](../evidence/m3-plugin-route.txt)에 있습니다.

운영자는 대화창 밖에서 결정합니다. `echo '{"op":"pending"}' | nrk-control /운영자전용/state/control.sock`으로 바뀌는 내용, 되돌리는 법, 비용(직접 수리 0 sat, 도움 요청은 정한 수리비)을 확인하고 `{"op":"decide","case_id":"…","approve":true}` 또는 `false`를 보냅니다. 도우미가 제안한 사건은 `pending`에 보이는 `round`(제안 번호)를 함께 보내야 승인됩니다(`"round":1`). 그 사이 제안이 바뀌었으면 거절되므로, 본 것과 다른 제안이 승인되지 않습니다. 승인 웹 화면을 쓰려면 `{"op":"prepare","case_id":"…"}`로 일회용 코드를 받아 `/approve/<case_id>`에서 ‘이번 한 번 승인’ 또는 ‘거절’을 누릅니다. 승인 한 번에 실행은 한 번이며, 실행 직전에 장애를 다시 확인해 이미 회복됐으면 실행하지 않습니다(`recovered_before_execution`). 실행 후 노드를 다시 읽어 통과해야 `resolved`가 됩니다. 수리비 사건의 `decide`는 실행까지 마치고 바로 답하며, 재검사와 지급은 이어서 진행되므로 `pending`이나 `repair_status`로 확인합니다.

## 제거와 복구

```sh
plugin/install.sh uninstall --for codex --dry-run
plugin/install.sh uninstall --for codex
```

대상 이름을 바꿔 각 도구별로 실행합니다. 설치 전후 파일 해시와 백업 경로는 `~/.local/state/nrk/<대상>/installed.json`에 기록합니다. 기존 파일은 권한과 함께 원복하고 백업은 남깁니다. 같은 이름의 기존 설정, 패키지, 수정된 설치 파일이 있으면 덮어쓰지 않고 중단합니다. Cursor 설정은 표준 JSON이어야 하며 병합 시 들여쓰기가 바뀝니다. 홈 밖의 설정 경로와 대상 파일 심볼릭 링크는 지원하지 않습니다.

한국어 스킬의 원본은 [agent-skill.md](../src/nrk/agent-skill.md)입니다. 소스 트리의 링크를 설치할 때 일반 파일로 복사하므로 배포 시에는 설치된 폴더를 사용하세요. 공개 카탈로그 등록용 패키지는 아닙니다.

## 선택형 설명 엔진

기본 진단은 로컬 규칙입니다. CLI 목록은 실행 파일 유무만 표시합니다. 각 CLI는 기존 구독 로그인이 필요합니다. 엔진에는 방금 잰 측정값(켜짐 여부와 개수)만 보내고, 정해진 선택지 중 하나와 한국어 원인 문장 하나를 받습니다. 선택이 측정값과 맞지 않으면 코드가 버리고 기본 진단을 씁니다. 원본 로그, 주소, 승인 정보는 보내지 않습니다. 시간 초과나 출력 오류가 발생하면 `engine=rules`와 `fallback_reason`을 반환합니다. 모델 문장은 추정이며 수리 여부와 실행 권한은 코드와 운영자가 결정합니다.

[터미널 예시](DEMO_TRANSCRIPT.md) · `uv run pytest -q tests/test_engines.py`
