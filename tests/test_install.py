"""U1/A01: scripted install, re-run safety, doctor rows, and a second node layout."""
import grp
import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from nrk import cli, doctor, install
from nrk.executor import EXECUTOR_PERMISSIONS
from nrk.install import Answers, InstallError
from nrk.permissions import READS, macaroon_permissions
from nrk.rpc import Lnd, RPCError, config

LOG = logging.getLogger("nrk.e2e")
AGENT = "nrk-agent-test"
AGENT_UID = 65534 if os.getuid() != 65534 else 65533


def varint(n):
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def field(number, payload):
    return varint(number << 3 | 2) + varint(len(payload)) + payload


def macaroon(permissions):
    """Minimal LND v2 macaroon: only the identifier the decoder reads."""
    ops = b"".join(field(3, field(1, entity.encode()) + field(2, action.encode()))
                   for entity, action in sorted(permissions))
    ident = b"\x03" + field(1, b"nonce") + field(2, b"0") + ops
    return b"\x02" + b"\x02" + varint(len(ident)) + ident + b"\x00"


def run_cli(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["nrk", *argv])
    return cli.main()


def spare_group():
    """A group the operator belongs to that is not the operator's primary group,
    so stock LND files (group = primary group) stay out of the agent's reach."""
    spare = sorted(set(os.getgroups()) - {0, os.getgid()},
                   key=lambda gid: grp.getgrgid(gid).gr_name != "users")
    if spare:
        return spare[0]
    pytest.skip("operator needs a second group for the shared agent group")


def fake_agent(monkeypatch, gid):
    """Seam: a distinct agent account that shares the operator's real group."""
    user = SimpleNamespace(pw_uid=AGENT_UID, pw_name=AGENT, pw_gid=gid)
    monkeypatch.setattr(install, "agent_account",
                        lambda name: (user, [gid]) if name == AGENT else (_ for _ in ()).throw(KeyError(name)))
    monkeypatch.setattr(doctor, "account", lambda name=None, uid=None: (AGENT_UID, [gid]))


# ---- fast tests -----------------------------------------------------------------

def test_answers_file_keys(tmp_path):
    path = tmp_path / "answers.json"
    path.write_text(json.dumps({"agent_user": "x", "seed": "never"}))
    with pytest.raises(InstallError, match=r"\[답변 파일\].*seed"):
        Answers.load(path)
    path.write_text("[1]")
    with pytest.raises(InstallError, match="JSON 객체"):
        Answers.load(path)
    path.write_text(json.dumps({"agent_user": " a "}))
    answers = Answers.load(path)
    assert answers("agent_user") == "a"
    with pytest.raises(ValueError, match="network"):
        answers("network")


def test_account_step_refuses_same_user(tmp_path, monkeypatch, capsys):
    me = SimpleNamespace(pw_uid=os.geteuid(), pw_name="me", pw_gid=os.getgid())
    monkeypatch.setattr(install, "agent_account", lambda name: (me, [os.getgid()]))
    answers = tmp_path / "answers.json"
    answers.write_text(json.dumps({"agent_user": "me",
                                   "shared_group": grp.getgrgid(os.getgid()).gr_name,
                                   "agent_dir": str(tmp_path / "agent")}))
    assert run_cli(monkeypatch, "init", "--answers", str(answers)) == 1
    error = capsys.readouterr().err
    assert "[계정 확인]" in error and "다시 시도:" in error
    assert not (tmp_path / "agent").exists()


def test_interactive_path_asks_the_same_questions(monkeypatch):
    asked = []
    replies = iter(["me", grp.getgrgid(os.getgid()).gr_name])
    monkeypatch.setattr("builtins.input", lambda label: asked.append(label) or next(replies))
    me = SimpleNamespace(pw_uid=os.geteuid(), pw_name="me", pw_gid=os.getgid())
    monkeypatch.setattr(install, "agent_account", lambda name: (me, [os.getgid()]))
    with pytest.raises(InstallError, match=r"\[계정 확인\]"):
        install.wizard()
    assert asked == [install.QUESTIONS["agent_user"] + " > ",
                     install.QUESTIONS["shared_group"] + " > "]


def test_doctor_rows(tmp_path):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(mode=0o750)
    agent_dir.chmod(0o750)
    shared = agent_dir / "agent.json"
    shared.write_text("{}")
    shared.chmod(0o640)
    assert doctor.agent_files([agent_dir, shared])["ok"]
    shared.chmod(0o644)
    bad = doctor.agent_files([agent_dir, shared])
    assert not bad["ok"] and "agent.json" in bad["detail"] and bad["retry"]
    shared.chmod(0o600)
    assert not doctor.agent_files([shared])["ok"]  # the agent group could not read it
    assert doctor.owner_files([shared])["ok"]
    shared.chmod(0o640)
    assert not doctor.owner_files([shared])["ok"]
    assert not doctor.owner_files([tmp_path / "missing"])["ok"]

    reads = {("uri", "/lnrpc.Lightning/" + name) for name in READS}
    assert doctor.read_scope(macaroon(reads))["ok"]
    assert not doctor.read_scope(macaroon(reads | {("offchain", "write")}))["ok"]
    assert doctor.executor_scope(macaroon(EXECUTOR_PERMISSIONS))["ok"]
    assert not doctor.executor_scope(macaroon(EXECUTOR_PERMISSIONS | {("onchain", "write")}))["ok"]
    assert not doctor.executor_scope(b"junk")["ok"]

    assert doctor.networks_equal("regtest", "regtest", "regtest")["ok"]
    assert not doctor.networks_equal("regtest", "signet")["ok"]
    assert not doctor.networks_equal("regtest", "regtest", "signet")["ok"]
    assert not doctor.networks_equal(None, "regtest")["ok"]

    assert doctor.distinct_users(1000, 1001, [50], 50)["ok"]
    assert not doctor.distinct_users(1000, 1000, [50], 50)["ok"]
    assert not doctor.distinct_users(1000, 0, [50], 50)["ok"]
    assert not doctor.distinct_users(1000, 1001, [7], 50)["ok"]
    assert not doctor.distinct_users(1000, None, [], 50)["ok"]

    class On(Lnd):
        def network(self):
            return self.grpc

    mainnet = On("https://127.0.0.1:1", Path("c"), Path("m"), grpc="mainnet")
    assert doctor.write_lock("mainnet", mainnet) == doctor.row(
        "메인넷 쓰기·지급 잠금", True, "메인넷: 쓰기와 지급 잠김")
    # A guard that lets mainnet through must fail the row.
    leaky = On("https://127.0.0.1:1", Path("c"), Path("m"), grpc="regtest")
    assert not doctor.write_lock("mainnet", leaky)["ok"]
    assert doctor.write_lock("regtest", leaky)["ok"]

    assert doctor.line(doctor.row("검사", True, "값")) == "통과 · 검사 · 값"
    assert doctor.line(doctor.row("검사", False, "값", "고치기")) == "실패 · 검사 · 값 · 다시 시도: 고치기"


def test_doctor_unreadable_config(tmp_path, monkeypatch, capsys):
    assert run_cli(monkeypatch, "doctor", "--config", str(tmp_path / "none.json")) == 1
    assert capsys.readouterr().out.startswith("실패 · 에이전트 설정 읽기")
    assert run_cli(monkeypatch, "--config", str(tmp_path / "none.json"), "doctor") == 1


# ---- regtest ----------------------------------------------------------------------

def snapshot(*roots):
    return {path: (path.read_bytes() if path.is_file() else None, path.stat().st_mode)
            for root in roots for path in [root, *sorted(root.rglob("*"))]}


def apply_core_snippets(btc_dir, owners):
    """The operator step from README: merge rpcauth lines, keep rpcwhitelistdefault=0."""
    lines = [line for owner in owners for line in (owner / "core-rpc.conf").read_text().splitlines()
             if line.startswith(("rpcauth=", "rpcwhitelist="))]
    conf = btc_dir / "bitcoin.conf"
    conf.write_text(conf.read_text() + "\n".join(lines) + "\n")


@pytest.mark.e2e
def test_install_bare_and_umbrel_layouts(tmp_path, monkeypatch, capsys):
    from nrk.demo.lab import LND, lab

    gid = spare_group()
    fake_agent(monkeypatch, gid)
    group = grp.getgrgid(gid).gr_name
    with lab() as (root, btc, a, b, cli_a, address, core):
        cookie = core.owner_credential
        # Node b as an Umbrel-style tree: copies, the lab's own files stay in place.
        home = tmp_path / "home"
        umbrel_lnd = home / "umbrel/app-data/lightning/data/lnd"
        (umbrel_lnd / "data/chain/bitcoin/regtest").mkdir(parents=True)
        shutil.copy(b.cert, umbrel_lnd / "tls.cert")
        umbrel_admin = umbrel_lnd / "data/chain/bitcoin/regtest/admin.macaroon"
        shutil.copy(b.admin_mac, umbrel_admin)  # keeps LND's own mode
        umbrel_cookie = home / "umbrel/app-data/bitcoin/data/bitcoin/regtest/.cookie"
        umbrel_cookie.parent.mkdir(parents=True)
        shutil.copy(cookie, umbrel_cookie)
        umbrel_cookie.chmod(0o600)

        layouts = {
            "bare": (a, root / "lnd-0/tls.cert", a.admin_mac, cookie),
            "umbrel": (b, umbrel_lnd / "tls.cert", umbrel_admin, umbrel_cookie),
        }
        installs = {}
        for layout, (node, cert, admin, credential) in layouts.items():
            base = tmp_path / layout
            base.mkdir()
            answers = {
                "agent_user": AGENT, "shared_group": group, "layout": layout,
                "network": "regtest", "lnd_tls_cert": str(cert),
                "lnd_admin_macaroon": str(admin), "lnd_rest_url": node.url,
                "core_rpc_url": core.url, "core_credential": str(credential),
                "agent_dir": str(base / "agent"), "owner_dir": str(base / "owner"),
                "skill_root": str(base / "skills"), "lnd_grpc": node.grpc,
                "lncli": str(LND / "lncli"),
            }
            made = [base / "agent", base / "owner", base / "skills"]

            # A wrong network answer is blocked before anything is written or minted.
            minted, bakery = [], install.bakery
            monkeypatch.setattr(install, "bakery", lambda *args: minted.append(args))
            for wrong in ("signet", "mainnet"):
                path = base / f"wrong-{wrong}.json"
                extra = {"lnd_read_macaroon": str(admin)} if wrong == "mainnet" else {}
                path.write_text(json.dumps({**answers, "network": wrong, **extra}))
                assert run_cli(monkeypatch, "init", "--answers", str(path)) == 1
                assert "[노드 확인]" in capsys.readouterr().err
                assert not any(item.exists() for item in made) and minted == []
            monkeypatch.setattr(install, "bakery", bakery)

            LOG.info("%s: admin.macaroon as LND left it: mode %o", layout, admin.stat().st_mode & 0o777)
            # If the shared group is the group of LND's admin.macaroon the agent could read it.
            path = base / "same-group.json"
            admin_group = grp.getgrgid(admin.stat().st_gid).gr_name
            path.write_text(json.dumps({**answers, "shared_group": admin_group}))
            fake_agent(monkeypatch, admin.stat().st_gid)
            assert run_cli(monkeypatch, "init", "--answers", str(path)) == 1
            assert "관리자 권한 파일" in capsys.readouterr().err
            assert not any(item.exists() for item in made)
            fake_agent(monkeypatch, gid)

            path = base / "answers.json"
            path.write_text(json.dumps(answers))
            assert run_cli(monkeypatch, "init", "--answers", str(path)) == 0
            printed = capsys.readouterr().out
            agent_json = base / "agent/agent.json"
            profile = json.loads(agent_json.read_text())
            socket_path = str(base / "agent/executor.sock")
            assert profile["agent_socket"] == socket_path and profile["layout"] == layout
            assert f"--agent-socket {socket_path}" in printed
            assert f"--agent-uid {AGENT_UID}" in printed

            # Executor macaroon is exactly the executor's allowed set.
            owner = base / "owner"
            assert set(macaroon_permissions((owner / "executor.macaroon").read_bytes())) == EXECUTOR_PERMISSIONS

            # The agent's read macaroon reads, and LND itself refuses a write with it.
            _, agent_lnd, _ = config(agent_json)
            assert agent_lnd.read("GetInfo")["identity_pubkey"] == node.read("GetInfo")["identity_pubkey"]
            with pytest.raises(RPCError) as refused:
                agent_lnd._request("POST", "/v1/invoices", agent_lnd.read_mac.read_bytes(),
                                   body={"value": "1", "memo": "nrk scope test"}, operation="AddInvoice")
            assert refused.value.status is not None
            LOG.info("%s: LND refused a write with the agent macaroon (HTTP %s)", layout, refused.value.status)

            # A second run against the same folders is refused; nothing changes, nothing is minted.
            before = snapshot(*made)
            monkeypatch.setattr(install, "bakery", lambda *args: minted.append(args))
            assert run_cli(monkeypatch, "init", "--answers", str(path)) == 1
            error = capsys.readouterr().err
            assert "[폴더 확인]" in error and "nrk doctor" in error
            assert snapshot(*made) == before and minted == []
            monkeypatch.setattr(install, "bakery", bakery)
            installs[layout] = (agent_json, owner / "executor.json")

        # Before the operator applies core-rpc.conf, doctor reports Core as failing.
        rows = doctor.run(installs["bare"][0])
        assert [row["ok"] for row in rows if row["check"] == "Core 연결과 네트워크"] == [False]

        # Operator step: merge both snippets and restart Core. LND reads Core's cookie
        # only at start, so this lab's two LND processes are restarted after Core.
        apply_core_snippets(root / "btc", [executor_json.parent for _, executor_json in installs.values()])
        restarted = []
        try:
            restart_nodes(root, btc, (a, b), restarted)
            bin_dir = Path(sys.executable).parent
            for layout, (agent_json, executor_json) in installs.items():
                diagnosed = subprocess.run([bin_dir / "nrk", "--config", agent_json, "diagnose"],
                                           capture_output=True, text=True, timeout=60)
                assert diagnosed.returncode == 0, diagnosed.stderr
                assert "장애" in json.loads(diagnosed.stdout)
                rows = doctor.run(agent_json, executor_json, AGENT)
                assert all(row["ok"] for row in rows), [doctor.line(row) for row in rows]
                assert run_cli(monkeypatch, "doctor", "--config", str(agent_json),
                               "--owner-config", str(executor_json)) == 0
                out = capsys.readouterr().out.splitlines()
                assert len(out) == 9 and all(line.startswith("통과 · ") for line in out)
                LOG.info("%s doctor:\n%s", layout, "\n".join(out))

                if os.environ.get("NRK_TEST_CROSS_UID") == "1":
                    cross_user_check(agent_json, executor_json, gid)
                else:
                    LOG.info("cross-uid file check skipped (set NRK_TEST_CROSS_UID=1)")
        finally:
            for process in reversed(restarted):
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def restart_nodes(root, btc, nodes, started):
    from nrk.demo.lab import CORE, LND, command, eventually

    for index, node in enumerate(nodes):
        command([LND / "lncli", f"--lnddir={root / f'lnd-{index}'}", "--network=regtest",
                 f"--rpcserver={node.grpc}", "stop"])
    eventually(lambda: all(down(node) for node in nodes), 60)
    btc("stop")
    eventually(lambda: not (root / "btc/regtest/bitcoind.pid").exists()
               and btc("getblockcount", readiness=True) is None, 60)

    def spawn(args, log):
        with log.open("wb") as stream:
            started.append(subprocess.Popen(args, stdout=stream, stderr=subprocess.STDOUT))

    spawn([CORE / "bitcoind", f"-datadir={root / 'btc'}"], root / "core-restart.out")
    eventually(lambda: btc("getblockcount", readiness=True), 60)
    for index in range(len(nodes)):
        directory = root / f"lnd-{index}"
        spawn([LND / "lnd", f"--lnddir={directory}"], directory / "lnd-restart.out")
    eventually(lambda: all(responds(node) for node in nodes), 90)
    LOG.info("core and both LND restarted with the merged rpcauth lines")


def down(node):
    try:
        node.read("GetInfo")
    except RPCError as exc:
        return exc.status is None
    return False


def responds(node):
    try:
        return node.read("GetInfo")["synced_to_chain"]
    except RPCError:
        return False


def cross_user_check(agent_json, executor_json, gid):
    """A real second uid: with the shared group it reads agent files, never owner files."""
    agent_dir, owner_dir = agent_json.parent, executor_json.parent
    agent_files = ["agent.json", "lnd-read.macaroon", "core-read", "lnd-tls.cert"]
    owner_files = ["executor.json", "executor.macaroon", "core-executor"]
    script = """
import os, sys
uid, gid, agent_dir, owner_dir = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4]
agent_files, owner_files = sys.argv[5].split(","), sys.argv[6].split(",")
owner_fd = os.open(owner_dir, os.O_RDONLY | os.O_DIRECTORY)
parent_fd = os.open(os.path.dirname(agent_dir), os.O_RDONLY | os.O_DIRECTORY)
os.setgroups([gid])
os.setgid(uid)
os.setuid(uid)
agent_fd = os.open(os.path.basename(agent_dir), os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
for name in agent_files:
    os.close(os.open(name, os.O_RDONLY, dir_fd=agent_fd))
for name in owner_files:
    try:
        os.close(os.open(name, os.O_RDONLY, dir_fd=owner_fd))
    except PermissionError:
        continue
    raise AssertionError("agent uid opened an owner file")
"""
    done = subprocess.run(["sudo", "-n", sys.executable, "-c", script, str(AGENT_UID), str(gid),
                           str(agent_dir), str(owner_dir), ",".join(agent_files), ",".join(owner_files)],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr[-400:]
    LOG.info("separate uid with the shared group read agent files and was refused owner files")
