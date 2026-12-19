# 노드 수리 에이전트 키트

Bitcoin Core·Knots와 LND의 상태를 진단합니다. 운영자가 따로 실행하는 프로그램에서
Core 네트워크 켜기와 등록된 라이트닝 상대에 다시 연결하기를 승인할 수 있습니다.
강제 종료, 백업 복원, 온체인 송금은 실행 명령에 포함되지 않습니다.

> **상태: 실험 단계 시제품입니다.** 검증은 일회용 regtest 노드(Bitcoin Core 32.1, LND 0.21.8-beta)에서만 했습니다.
> 실제 자금이 있는 메인넷 노드에서는 쓰지 마세요. 보증 없이 제공하며, 사용에 따른 책임은 사용자에게 있습니다.

## 설치

Linux에서 Python 3.11 이상과 `uv`를 사용합니다. 아래 명령은 이 저장소를 복제한 폴더에서 실행합니다.

```sh
uv tool install .
nrk init                          # 질문에 하나씩 답하기
nrk init --answers answers.json   # 같은 질문의 답을 파일로 주기
```

1. 운영자와 에이전트에 서로 다른 일반 OS 계정을 사용합니다. 에이전트가 운영자 권한으로
   명령을 실행하거나 운영자의 브라우저를 제어할 수 없는 환경에서 사용합니다. 두 계정이
   공유하는 그룹에는 읽기 설정만 줍니다. 공유 그룹은 노드 파일의 그룹과 다른 전용 그룹으로
   만듭니다. LND가 `admin.macaroon`을 그룹 읽기 권한으로 만들어도 에이전트 계정이 그 파일을
   읽을 수 없으면 설치할 수 있고, 읽을 수 있으면 설치를 멈춥니다. 설치 폴더와 스킬 폴더의
   상위 경로는 각 계정에서 필요한 범위까지 접근할 수 있어야 합니다.
2. `nrk init`은 일반 설치(`bare`), Umbrel(`umbrel`), StartOS(`start9`)의 후보 경로를 보여
   줍니다. 운영자가 실제 경로와 로컬 주소를 입력하면 LND와 Core의 네트워크를 확인합니다.
   기본값이 아닌 포트도 주소에 그대로 적습니다. 시험망에서는 에이전트용 조회 매커룬과
   실행기용 매커룬을 발급합니다. 메인넷에서는 아래 명령으로 준비한 진단용 매커룬을 선택합니다.
3. 모든 확인은 첫 파일을 쓰기 전에 끝납니다. 실패하면 실패한 단계와 다시 시도하는 방법을
   표시합니다. 이미 있는 폴더와 스킬은 덮어쓰지 않으며, 이때는 매커룬과 Core 계정도 새로
   발급하지 않습니다.
4. 운영자가 생성된 `core-rpc.conf`를 기존 설정에 반영하고 Core를 다시 시작합니다. 조회 계정은
   블록체인·네트워크 상태만, 실행기 계정은 네트워크 켜기만 호출합니다. 기존 설정 값과 합칠 때
   `rpcwhitelistdefault=0`을 확인합니다. Core를 다시 시작하면 쿠키가 바뀌므로 쿠키로 Core에
   연결하는 LND도 다시 시작합니다. 설치 도구가 실행 중인 노드를 변경하거나 재시작하는
   동작은 없습니다.
5. 에이전트 계정에서 `nrk --config /경로/agent.json diagnose`와
   `nrk --config /경로/agent.json playbooks`를 실행합니다. Claude Code·Gemini CLI용 JSON과
   Codex용 TOML을 기존 MCP 설정에 병합할 수 있습니다. 에이전트가 `nrk-mcp`를 실행할 수
   있도록 해당 계정에도 패키지를 설치합니다.

답변 파일은 질문 이름을 키로 한 JSON 객체입니다. 모르는 키가 있으면 거부합니다.
메인넷에서는 `lnd_admin_macaroon`, `lnd_grpc`, `lncli` 대신 `lnd_read_macaroon`을 적습니다.
아래는 Umbrel 형태의 폴더와 기본값이 아닌 포트를 쓰는 regtest 예시입니다.

```json
{"agent_user": "nrk-agent", "shared_group": "nrk", "layout": "umbrel", "network": "regtest",
 "lnd_tls_cert": "/home/umbrel/umbrel/app-data/lightning/data/lnd/tls.cert",
 "lnd_admin_macaroon": "/home/umbrel/umbrel/app-data/lightning/data/lnd/data/chain/bitcoin/regtest/admin.macaroon",
 "lnd_rest_url": "https://127.0.0.1:18080", "lnd_grpc": "127.0.0.1:20009", "lncli": "/usr/local/bin/lncli",
 "core_rpc_url": "http://127.0.0.1:18443",
 "core_credential": "/home/umbrel/umbrel/app-data/bitcoin/data/bitcoin/regtest/.cookie",
 "agent_dir": "/srv/nrk/agent", "owner_dir": "/home/umbrel/nrk-owner", "skill_root": "/srv/nrk/skills"}
```

설치가 끝나면 아래 점검을 다시 실행할 수 있습니다. 항목마다 한 줄로 통과·실패와 다시 시도할
방법을 표시하고, 모두 통과할 때만 종료 코드 0을 돌려줍니다. 에이전트 계정에서는
`--config`만으로 LND·Core 연결과 네트워크, 두 노드의 네트워크 일치, 조회 매커룬 범위,
에이전트 파일 권한, 메인넷 쓰기·지급 잠금을 확인합니다. 운영자 계정에서 `--owner-config`를
더하면 운영자 파일 권한, 실행기 매커룬 범위, 두 계정의 분리도 확인합니다.

```sh
nrk doctor --config /경로/agent.json
nrk doctor --config /경로/agent.json --owner-config /운영자/폴더/executor.json [--agent-user nrk-agent]
```

시험망 설치의 `agent.json`에는 `agent_socket`(에이전트 폴더의 `executor.sock`)이 들어갑니다.
`nrk init`이 표시하는 `nrk-executor` 명령에는 같은 경로의 `--agent-socket`이 포함됩니다.
에이전트 폴더는 공유 그룹에 열려 있어 에이전트 계정이 이 소켓에 접근할 수 있습니다.

메인넷 진단용 매커룬은 운영자가 LND 관리자 권한으로 직접 발급합니다. 아래 예시는
기본 로컬 LND gRPC 주소를 사용합니다. 설치 환경에 맞게 TLS 인증서 경로와 필요한 경우
`--rpcserver`, `--macaroonpath`를 지정합니다.

```sh
lncli --network=mainnet --tlscertpath="$HOME/.lnd/tls.cert" bakemacaroon \
  --save_to=./nrk-read.macaroon \
  uri:/lnrpc.Lightning/GetInfo uri:/lnrpc.Lightning/ListChannels \
  uri:/lnrpc.Lightning/PendingChannels uri:/lnrpc.Lightning/ListPeers \
  uri:/lnrpc.Lightning/WalletBalance
```

`nrk init`에서 `./nrk-read.macaroon`을 선택합니다. LND 기본 `readonly.macaroon`은
인보이스 등 진단 범위 밖의 조회 권한이 포함되어 거부됩니다. 메인넷 설정은 조회용으로 생성됩니다.

LND HTTPS와 Core HTTP는 루프백에 있어야 합니다. Umbrel·StartOS가 별도 컨테이너 주소를
사용하면 해당 서비스에서 확인한 로컬 RPC 연결이 필요합니다. regtest에서 일반 설치 형태와
Umbrel 형태의 폴더, 기본값이 아닌 포트로 답변 파일 설치와 `nrk doctor`를 시험했습니다.
실제 Umbrel·StartOS 장비에 설치한 시험은 아직 없습니다.
[LND 설정](https://github.com/lightningnetwork/lnd/blob/master/sample-lnd.conf),
[Umbrel LND](https://github.com/getumbrel/umbrel-apps/blob/master/lightning/docker-compose.yml),
[StartOS 연결 안내](https://docs.start9.com/bitcoin-guides/lightning-wallets.html)

## AI 진단 도구 (자기 키 사용)

진단은 기본 규칙으로 인터넷 없이 됩니다. AI를 고르면 모델이 잰 값 10개만 보고 원인을 고르고,
코드가 같은 값으로 그 답을 다시 확인해 맞을 때만 씁니다. 실패·시간 초과·불일치는 기본 규칙으로 돌아갑니다.

- `claude`·`codex`·`gemini`: 이 컴퓨터에 로그인된 CLI를 씁니다.
- `openai`·`anthropic`: 사용자가 가진 API 키를 씁니다 (bring your own key). 키는 시연 프로세스의
  환경 변수로만 받습니다: `OPENAI_API_KEY`(기본 모델 `gpt-6-luna`), `ANTHROPIC_API_KEY`(기본 모델
  `claude-haiku-5-5`). 모델은 `NRK_OPENAI_MODEL`·`NRK_ANTHROPIC_MODEL`로 바꿀 수 있습니다.
  키를 파일·로그·저장소에 쓰지 않습니다. 보내는 것은 질문문과 측정값뿐입니다.

## 사건을 열고 승인하기

운영자 계정에서 `nrk init`이 표시한 `nrk-executor` 명령을 실행합니다. 재연결 대상이 있으면
실행기 설정에 `"registered_peer": "공개키@호스트:포트"`를 추가합니다. 이 주소는 운영자가
확인하며 에이전트와 돕는 사람은 등록된 주소를 바꿀 수 없습니다. 아래 예시는 기본 포트를
사용합니다.

```sh
printf '%s\n' '{"op":"open","seconds":600}' | nrk-control /운영자/폴더/control.sock
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 ListChannels
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 propose --proposal proposal.json
```

운영자는 첫 명령이 돌려준 사건 번호와 토큰을 돕는 사람에게 전달합니다. 사건 토큰 파일에는
토큰만 넣고 소유자만 읽을 수 있게 합니다. 창구에서 `GetInfo`, `ListChannels`,
`PendingChannels`를 읽을 수 있습니다. 주소와 공개키, 채널 지점은 같은 사건 안에서 일정한
가명으로 바뀝니다. 노드의 매커룬은 실행기 폴더에 둡니다. 다른 호스트에 창구를 열려면
`--gateway-bind`와 `--gateway-tls CERT KEY`로 주소와 TLS를 지정합니다.

제안 JSON에는 `case_id`, `template`, `params`, `rationale`을 넣습니다. 허용된 형태는
`enable_core_network`와 빈 `params` 객체, `reconnect_peer`와
`{"peer":"창구에서 받은 상대 가명"}`, 또는 `update_peer_address`와
`{"address":"호스트:포트"}`입니다. `update_peer_address`는 등록된 공개키를 그대로 두고 새
주소로 한 번 연결하며, 재검사를 통과해야 새 주소를 등록합니다. 실패하면 기존 주소를 그대로
둡니다. 이유는 승인 화면에 표시됩니다.

### 수리비가 있는 사건

수리비를 걸려면 사건을 열 때 `sats`와 `verify_seconds`를 함께 넣습니다. 에이전트의
`request_help`를 운영자가 승인해도 같은 조건의 사건이 열립니다. 수리비는 등록된 상대 노드
운영자에게 갑니다. 운영자와 돕는 사람은 서로의 노드 권한을 받지 않습니다.

```sh
printf '%s\n' '{"op":"open","seconds":600,"sats":1000,"verify_seconds":10}' | nrk-control /운영자/폴더/control.sock
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 terms
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 propose --proposal proposal.json
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 invoice --node helper-node.json
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 settle --node helper-node.json
nrk helper http://127.0.0.1:8767 /경로/사건토큰파일 result
```

`terms`는 금액, 결제 해시, 확인 기준과 확인 시간만 보여 줍니다. 돕는 사람은 자기 노드에서
`invoice`로 그 해시의 홀드 인보이스를 만들어 보냅니다. `helper-node.json`에는 `url`, `cert`,
홀드 인보이스 호출만 허용한 `macaroon`, `GetInfo`만 허용한 `info_macaroon`을 넣습니다.
다른 권한이 든 매커룬은 거절합니다. 실행기는 해시, 금액, 받는 노드(등록된 상대),
만료 시간을 확인하고 사건마다 인보이스를 하나만 받습니다. 인보이스가 없으면 승인할 수
없습니다.

승인하면 기준값(노드 ID, 채널 목록, 잔액)을 기록하고 작업을 한 번 실행합니다. 재검사로
복구를 확인한 뒤에 고쳐진 채널로 수리비를 수수료 0으로 묶습니다. 묶인 상태에서 같은 채널
활성, 상대 연결, 동기화, 채널과 잔액 유지를 다시 확인하고 통과하면 비밀값을 공개합니다.
`settle`은 운영자 결정을 기다렸다가 공개되면 자기 인보이스를 정산하고, 취소되면
인보이스를 취소합니다. 단계는 `holding`을 거쳐 `paid` 또는 `unpaid`로 끝납니다. 작업이
재검사를 통과하지 못하면 아무것도 보내지 않습니다. 결제 결과를 확인하지 못하면 `unknown`
(지급 확인 중)으로 두고 같은 결제를 다시 읽을 뿐 두 번 보내지 않습니다.

수리비 사건이 끝나면 사건 매커룬을 폐기합니다. 노드 조회는 끝나고 `result`와 정산 조회는
실행기가 켜져 있는 동안 같은 토큰으로 계속 됩니다. `result`는 재검사 항목, 확인 시각, 지급
상태, 접근 종료 여부를 보여 줍니다. 실행기 매커룬에는 수리 권한에 더해 인보이스 해석,
결제 시작, 결제 조회 권한만 추가됩니다(`nrk.permissions.PAYER_PERMISSIONS`). 이 결제는
코드에 고정된 regtest 전용 경로이며 송금 계열 수리 명령은 계속 차단합니다.

```sh
printf '%s\n' '{"op":"prepare","case_id":"사건번호"}' | nrk-control /운영자/폴더/control.sock
printf '%s\n' '{"op":"revoke","case_id":"사건번호"}' | nrk-control /운영자/폴더/control.sock
```

`prepare` 뒤 운영자 브라우저에서 `http://127.0.0.1:8766/approve/사건번호`를 열면 변경과
되돌리는 방법이 표시됩니다. 운영자 소켓에서 받은 일회용 코드로 승인합니다. 연결 변경 전에
정적 채널 백업을 새 파일로 저장합니다. `revoke`는 창구 접근을 끊고 LND 권한을 폐기합니다.
만료 뒤에는 토큰으로 조회할 수 없습니다. 실행기를 재시작하면 진행 중 사건 세션은 종료되며
기존 매커룬은 자체 만료에 따릅니다. 실행기 전용 폴더의 `audit.jsonl`에 요청과 결과를 남깁니다.

## 시연 화면 (시험용 노드)

`nrk-demo`는 일회용 regtest 노드(Bitcoin Core 둘, LND 셋)를 직접 띄우고 운영자 화면과
조력자 휴대폰 화면을 엽니다. 화면의 값은 모두 그 노드에서 방금 읽은 것입니다.

```sh
uv sync --locked
uv run nrk-demo --port 8800          # 시작할 때 운영자용 일회용 주소와 플러그인 설정 경로를 출력
```

- 왼쪽은 수리 단계, 오른쪽은 **노드 실측값**입니다. 네트워크 켜짐, 연결된 노드 수, 블록 높이,
  채널 활성(내 쪽·상대 쪽), 마지막 결제, 수리비 인보이스 상태, 조력자 접근 권한을 1초마다 다시
  읽고, 고장 시 값과 지금 값을 나란히 보여 줍니다. 아래 **노드 호출 기록**에는 실제로 보낸
  호출과 노드의 응답이 순서대로 쌓입니다.
- 끝나면 고장 시와 끝난 뒤의 값을 표로 비교합니다. 실패하면 무슨 일이 있었는지, 잠겼던
  수리비가 어떻게 됐는지(LND가 돌려준 인보이스 상태), 다음에 할 일을 보여 주고 같은 고장으로
  새 사건을 열 수 있습니다.
- 사건이 끝나면 조력자의 조회 권한을 폐기합니다. 조력자 화면에는 확인 결과와 자기 노드가
  보고한 수리비 인보이스 상태만 남습니다.
- AI 도구에서 같은 시험용 노드를 고칠 수 있습니다. 출력된 `NRK_CONFIG` 경로를 AI 도구의
  환경 변수로 주면([플러그인 안내](plugin/README.md)) AI가 진단하고 `request_repair`로 수리를
  요청합니다. 요청은 운영자 화면의 “AI 도구에서 온 수리 요청”에 나타나고, 거기서 승인해야
  실행됩니다. 이 시연 프로그램은 한 OS 계정으로 돌기 때문에 계정 분리는 설치형 실행기에서
  확인합니다. 사람에게 맡기는 초대는 시연 화면의 단추로 보냅니다.

플러그인 경로 계약은 [PLUGIN-ROUTE.md](docs/PLUGIN-ROUTE.md)에 있습니다.

## 시험한 범위

- Core 32.1과 LND 0.21.8-beta의 일회용 regtest에서 프로그램을 분리해 조회, 제안, 운영자
  승인, 채널 재연결, 접근 폐기를 확인했습니다. 메인넷의 신규 발급·쓰기에는 코드 차단이
  있습니다. signet과 testnet4의 수리 경로도 허용하지만 실제 노드 시험은 regtest에서 했습니다.
- 같은 컴퓨터의 regtest에서 홀드 인보이스 지급·취소와 두 사람의 서명을 확인했습니다.
  지급 프로세스를 강제 종료한 시험에서는 별도로 보관한 시험용 암호화 키와 수취 LND의
  관리자 권한으로 취소했습니다. 운영자 재시작 후 재검증과 정산, 암호화 키의 영구 보관,
  설치형 실행기 연결, 원격 수취 노드, Tor 창구는 이후 범위입니다.
- 동기화 점검은 Core 연결과 피어 수, 헤더·블록 높이 및 선택적으로 지정한 데이터 디스크의
  여유 공간을 표시합니다. LND 동기화는 Core와 비교합니다. 비활성 채널은 상대의 연결 여부를
  표시하고, 대기 채널은 운영자가 확인할 상태를 보여 줍니다.

```sh
uv sync --locked
uv run pytest --log-disable=httpx -o log_cli=true
```

별도 OS 사용자로 실행기 권한 파일의 읽기 거부를 확인하려면 비밀번호 없이 `sudo -n`을
쓸 수 있는 시험 환경에서 `NRK_TEST_CROSS_UID=1`을 설정합니다.

로컬 시험에는 Bitcoin Core와 LND 바이너리가 필요합니다. 필요하면 `NRK_CORE_BIN`과
`NRK_LND_BIN`에 바이너리가 들어 있는 폴더를 지정합니다. 시험용 데이터는
`.nrklab/`에 남습니다. [M1 실행 기록](evidence/m1-regtest.txt) ·
[M2 실행 기록](evidence/m2-regtest.txt) ·
[M3 플러그인 경로 실행 기록](evidence/m3-plugin-route.txt) · [설계와 실제 동작의 차이](docs/DESIGN-NOTES.md)

## 라이선스

[MIT](LICENSE). 시연 화면의 `qr.js`는 [별도 고지](src/nrk/demo/web/THIRD_PARTY.md)를 따릅니다.
