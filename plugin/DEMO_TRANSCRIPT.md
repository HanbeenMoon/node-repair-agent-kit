# 터미널 시연 · AI 수리 경로

입력은 시험용 측정값입니다. 로그인된 Codex가 측정값만 보고 원인을 고르고 코드가 대조한 실제 실행 결과입니다(2026-12-17). 노드 변경이나 운영자 승인 기록은 아닙니다.

```console
$ uv run python -c 'from nrk.engines import diagnose; print(diagnose({"observations": {"core_network_active": False, "core_peers": 0, "core_blocks_behind": 6}}, "codex", 30))'
{'engine': 'codex', 'choice': 'enable_core_network', 'observed': ['비트코인 노드 네트워크: 꺼짐', '연결된 비트코인 노드: 0개', '밀린 블록: 6개'], 'cause': '비트코인 노드의 네트워크 스위치가 꺼져 있어 다른 노드와 연결되지 않고 최신 블록보다 6개 뒤처져 있습니다.', 'can_self_repair': True, 'why_human': None, 'next': '운영자 승인 화면에서 네트워크 켜기를 검토하세요.'}
```

스킬이 이어서 요청하는 문구의 예시입니다.

> 시험용 노드의 네트워크를 켤까요? 운영자 화면에서 변경 내용을 확인하고 승인해 주세요. 다시 끄면 원래 설정으로 돌아갑니다. 승인 후 피어에 연결되고 공급 노드와 높이와 블록 해시가 일치하는지 확인하세요.

실제 MCP 서버에 연결해 확인한 도구 목록입니다.

```console
$ uv run pytest -q -s tests/test_engines.py::test_handshake
['case_card', 'helper_proposal', 'lightning_summary', 'node_health', 'repair_playbooks']
```
