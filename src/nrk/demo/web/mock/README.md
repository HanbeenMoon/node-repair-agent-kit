# 노드 없는 리허설 (Amendment 3 모의 상태)

`web` 폴더에서 `python3 -m http.server 8823 --bind 127.0.0.1` 실행 후
[모의 계산대](http://127.0.0.1:8823/mock/)를 연다. 모든 값과 거절 응답은
지어낸 값이며 상태에 `simulated: true`가 붙어 화면 상단에 `simulated`가 보인다.
실제 노드나 결제 API는 호출하지 않는다.

모의 상태는 시연 화면의 상태 모양을 따른다: `live`(1초마다 새 `read_at`,
값이 바뀔 때만 쌓이는 `log`), `baseline`, `case.before`/`case.after`, `timeline[].live`,
`payout.invoice_state`/`refunded`, `case.failure`, `case/reopen`, 조력자 `view`/`access`/`result`,
`helper.access_closed`, `plugin.cases`와 `plugin/decide`.

- 거래 기록 수신 장애 재현 → 원인 찾기 → AI가 고치기 → 승인
- 결제 장애 재현 → 원인 찾기 → 사람에게 맡기기 → 초대 열기.
  같은 브라우저의 새 탭에서 별명을 입력하고 권한 밖 요청을 시험한 뒤 새 주소를 제안한다.
  주인 탭에서 승인하면 두 탭에 결과가 나타나고 조력자 탭은 결과만 보여 준다.
- `?fail`: 검증 실패. 사람 수리는 잠긴 수리비가 `CANCELED`로 돌아오고, 실패 설명과
  `같은 고장으로 다시 열기`(reopen)가 나온다. 다시 열면 옛 초대 링크는 만료 화면이 된다.
- `?plugin`: AI 도구(nrk-mcp)에서 온 승인 대기 사건 하나를 보여 준다.
- 처음으로를 누르면 모의 사건을 지운다.

브라우저의 같은 출처 저장소를 공유하므로 별도 기기에선 진행되지 않는다.
실제 휴대폰 시연에는 외부 연결 주소가 설정된 nrk-demo를 사용한다.
