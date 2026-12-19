"""Agent diagnosis and gateway-only helper commands."""
import argparse
import json
import sys
from pathlib import Path

from .repair import CASE_FAULTS, SYMPTOMS, build_card, faults, log_excerpt, propose, self_repair
from .rpc import RPCError, config


def load(path):
    return json.loads(Path(path).read_text())


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def parser():
    root = argparse.ArgumentParser(description="비트코인과 라이트닝 노드 진단 및 수리 제안")
    root.add_argument("--config", type=Path, help="로컬 설정 파일")
    commands = root.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="운영자와 에이전트 설정 만들기")
    init.add_argument("--answers", type=Path, help="질문 이름을 키로 한 JSON 답변 파일")
    doctor = commands.add_parser("doctor", help="설치 점검을 다시 실행")
    doctor.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="에이전트 설정 파일")
    doctor.add_argument("--owner-config", type=Path, help="운영자 실행기 설정 파일")
    doctor.add_argument("--agent-user", help="에이전트 OS 사용자 이름")
    commands.add_parser("playbooks", help="동기화와 채널 장애 점검")
    commands.add_parser("diagnose", help="상태를 읽고 발견한 장애를 표시")
    repair = commands.add_parser("repair", help="자동 수리 계획을 표시")
    card = commands.add_parser("card", help="민감 정보를 제외한 사건 카드 출력")
    card.add_argument("fault", choices=CASE_FAULTS)
    helper = commands.add_parser("propose", help="사건 카드에서 정해진 제안을 생성")
    helper.add_argument("card")
    gateway = commands.add_parser("helper", help="사건 창구 조회, 제안, 수리비 인보이스와 정산")
    gateway.add_argument("url")
    gateway.add_argument("token_file", type=Path)
    gateway.add_argument("action", choices=("GetInfo", "ListChannels", "PendingChannels", "propose",
                                            "terms", "invoice", "settle", "result"))
    gateway.add_argument("--proposal", type=Path)
    gateway.add_argument("--node", type=Path,
                         help="돕는 사람 자신의 LND 설정(url, cert, macaroon, info_macaroon)")
    gateway.add_argument("--wait", type=int, default=120, help="settle: 운영자 결정을 기다릴 초")
    return root


def main():
    root = parser()
    args = root.parse_args()
    if args.command not in {"propose", "helper", "init"} and not args.config:
        root.error("--config가 필요합니다.")
    try:
        if args.command == "init":
            from .install import Answers, InstallError, wizard
            try:
                wizard(Answers.load(args.answers) if args.answers else Answers())
            except InstallError as exc:
                # Fixed Korean text with the failed step and retry hint; no credential values.
                print(str(exc), file=sys.stderr)
                return 1
            return 0
        if args.command == "doctor":
            from .doctor import main as doctor
            return doctor(args.config, args.owner_config, args.agent_user)
        if args.command == "propose":
            show(propose(load(args.card)))
            return 0
        if args.command == "helper":
            from .gateway import helper_request, helper_send_invoice, helper_settle
            token = args.token_file.read_text().strip()
            if args.action in ("invoice", "settle"):
                if not args.node or not 1 <= args.wait <= 3_600:
                    root.error("invoice와 settle에는 --node가 필요합니다.")
                from .settlement import helper_node
                lnd = helper_node(args.node)
                # The hash of the invoice this helper made; settle acts on no other invoice.
                record = args.token_file.with_name(args.token_file.name + ".payment_hash")
                show(helper_send_invoice(args.url, token, lnd, record=record)
                     if args.action == "invoice" else
                     helper_settle(args.url, token, lnd, expected=record.read_text().strip(),
                                   wait=args.wait))
                return 0
            proposal = load(args.proposal) if args.proposal else None
            show(helper_request(args.url, token, args.action, proposal))
            return 0
        data, lnd, core = config(args.config)
        match args.command:
            case "playbooks":
                from .playbooks import assess
                show(assess(lnd, core, data.get("core_data_dir"), data.get("self_repair_peer")))
            case "diagnose":
                show({"장애": [SYMPTOMS[fault] for fault in faults(lnd, core)],
                      "로그": log_excerpt(data.get("logs", []))})
            case "repair":
                self_repair(lnd, core, data.get("backup_dir"),
                            trusted_peer=data.get("self_repair_peer"))
            case "card":
                show(build_card(lnd, core, args.fault, logs=data.get("logs", [])))
    except RPCError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (ValueError, TypeError, AttributeError, KeyError, OSError, EOFError):
        # Config, card and path exceptions can contain sensitive input.
        print("설정, 사건 파일, 권한 또는 승인 조건을 확인하세요.", file=sys.stderr)
        return 1
    return 0
