"""Prepare distinct operator and agent profiles without reconfiguring running nodes.

The interactive wizard and ``nrk init --answers FILE`` ask the same questions
through one code path. Every check runs before the first file is written.
"""

import grp
import hashlib
import hmac
import json
import os
import pwd
import secrets
import shlex
import shutil
import stat
import subprocess
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

from .executor import EXECUTOR_PERMISSIONS
from .permissions import READS, assert_read_only
from .rpc import Core, Lnd, RPCError, TEST_CHAINS, endpoint

LAYOUTS = ("bare", "umbrel", "start9")
# Answer-file keys are named after what the wizard asks.
QUESTIONS = {
    "agent_user": "진단 에이전트의 OS 사용자 이름",
    "shared_group": "운영자와 진단 에이전트가 공유하는 그룹 이름",
    "layout": "설치 유형 (bare / umbrel / start9)",
    "network": "네트워크 (mainnet / regtest / signet / testnet4)",
    "lnd_tls_cert": "LND TLS 인증서 경로",
    "lnd_read_macaroon": "미리 발급한 진단 전용 매커룬 경로",
    "lnd_admin_macaroon": "준비에 사용할 LND admin.macaroon 경로",
    "lnd_rest_url": "LND REST 주소 (예: https://127.0.0.1:8080)",
    "core_rpc_url": "Bitcoin Core 또는 Knots RPC 주소",
    "core_credential": "현재 Core RPC 권한 파일 경로",
    "agent_dir": "에이전트 설정을 만들 새 폴더 (에이전트가 상위 경로에 접근 가능해야 함)",
    "owner_dir": "운영자 설정을 만들 새 폴더",
    "skill_root": "한국어 에이전트 스킬의 상위 폴더 (예: ~/.agents/skills)",
    "lnd_grpc": "LND gRPC 주소 (예: 127.0.0.1:10009)",
    "lncli": "lncli 실행 파일 경로",
}
AGENT_SOCKET = "executor.sock"


class InstallError(ValueError):
    """A failed install step: fixed Korean text, answer-file key names and folder paths only."""

    def __init__(self, step, reason, retry):
        self.step = step
        super().__init__(f"설치 실패 [{step}] {reason} 다시 시도: {retry}")


@contextmanager
def step(name, retry):
    try:
        yield
    except InstallError:
        raise
    except RPCError as exc:
        raise InstallError(name, str(exc) + ".", retry) from None
    except (KeyError, OSError, subprocess.SubprocessError):
        # pwd/grp and file errors carry the supplied names and paths.
        raise InstallError(name, "계정, 그룹 또는 파일을 확인하지 못했습니다.", retry) from None
    except ValueError as exc:
        # Only this package's own Korean messages are shown; library text may echo input.
        text = str(exc)
        reason = text if any("\uac00" <= char <= "\ud7a3" for char in text) else "입력 값을 해석하지 못했습니다."
        raise InstallError(name, reason, retry) from None


class Answer(ValueError):
    pass


def prompt(label, candidates=()):
    available = [str(path) for path in candidates if path.exists()]
    if available:
        print("확인할 후보: " + ", ".join(available))
    value = input(label + " > ").strip()
    if not value:
        raise Answer("설치 값을 직접 지정하세요.")
    return value


class Answers:
    """One source of install answers: the keyboard, or a JSON file keyed by QUESTIONS."""

    def __init__(self, values=None):
        self.values = values

    @classmethod
    def load(cls, path):
        with step("답변 파일", "QUESTIONS 키만 담은 JSON 객체 파일을 지정하세요."):
            values = json.loads(Path(path).read_text())
            if not isinstance(values, dict):
                raise Answer("답변 파일은 JSON 객체여야 합니다.")
            unknown = sorted(set(values) - set(QUESTIONS))
            if unknown:
                raise Answer("알 수 없는 답변 키가 있습니다: " + ", ".join(unknown[:5]))
        return cls(values)

    def __call__(self, key, candidates=()):
        if self.values is None:
            return prompt(QUESTIONS[key], candidates)
        value = self.values.get(key)
        if not isinstance(value, str) or not value.strip():
            raise Answer(f"답변 파일에 {key} 값이 필요합니다.")
        return value.strip()

    def path(self, key, candidates=()):
        return Path(self(key, candidates)).expanduser().resolve()


def put(path, value, *, gid=None):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        if gid is not None:
            os.fchown(stream.fileno(), -1, gid)
            os.fchmod(stream.fileno(), 0o640)
        stream.write(value if isinstance(value, bytes) else value.encode())


def lncli_base(lncli, grpc, network, cert, admin):
    return [lncli, f"--rpcserver={grpc}", f"--network={network}", f"--tlscertpath={cert}",
            f"--macaroonpath={admin}"]


def lncli_probe(lncli, grpc, network, cert, admin, identity):
    """Check before any write that lncli reaches the same node over gRPC."""
    done = subprocess.run([*lncli_base(lncli, grpc, network, cert, admin), "getinfo"],
                          check=False, capture_output=True, text=True, timeout=15)
    if done.returncode or json.loads(done.stdout).get("identity_pubkey") != identity:
        raise ValueError("lncli로 같은 LND에 gRPC 연결하지 못했습니다.")


def bakery(lncli, grpc, network, cert, admin, output, permissions):
    done = subprocess.run(
        [*lncli_base(lncli, grpc, network, cert, admin), "bakemacaroon", f"--save_to={output}",
         *(f"{entity}:{action}" for entity, action in sorted(permissions))],
        check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
    )
    if done.returncode:
        raise ValueError("LND 전용 권한 발급에 실패했습니다.")
    output.chmod(0o600)


def core_profile(username, methods):
    password = secrets.token_urlsafe(32)
    salt = secrets.token_hex(16)
    digest = hmac.new(salt.encode(), password.encode(), hashlib.sha256).hexdigest()
    return (f"{username}:{password}\n",
            f"rpcauth={username}:{salt}${digest}\nrpcwhitelist={username}:{methods}\n")


def mainnet_read_command(cert):
    permissions = [f"uri:/lnrpc.Lightning/{method}" for method in READS]
    return shlex.join(["lncli", "--network=mainnet", f"--tlscertpath={cert}",
                       "bakemacaroon", "--save_to=./nrk-read.macaroon", *permissions])


# Account seams: tests replace these two functions, never the checks below.
def agent_account(name):
    user = pwd.getpwnam(name)
    return user, os.getgrouplist(user.pw_name, user.pw_gid)


def shared_group(name):
    return grp.getgrnam(name), os.getgroups()


def hidden_from_agent(path, user, user_groups):
    """Node admin files may keep their stock modes (LND writes admin.macaroon 0640),
    but the agent account must not be able to read them."""
    info = path.stat()
    if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o007 or info.st_uid == user.pw_uid
            or (info.st_mode & 0o070 and info.st_gid in user_groups)):
        raise ValueError("에이전트 계정이 읽을 수 있는 노드 관리자 권한 파일은 쓸 수 없습니다. "
                         "공유 그룹을 노드 파일 그룹과 다르게 만들거나 파일 권한을 줄이세요.")


def lnd_roots(layout, home):
    return {
        "bare": (home / ".lnd",),
        "umbrel": (home / "umbrel/app-data/lightning/data/lnd",
                   home / "umbrel/app-data/lightning/data/.lnd",
                   Path("/home/umbrel/umbrel/app-data/lightning/data/lnd"), Path("/data/.lnd")),
        "start9": (Path("/data"), Path("/data/.lnd")),
    }[layout]


def wizard(ask=None):
    ask = ask or Answers()
    with step("계정 확인", "에이전트 전용 OS 계정과 두 계정이 함께 속한 그룹을 만든 뒤 다시 실행하세요."):
        if os.geteuid() == 0:
            raise ValueError("일반 운영자 계정에서 실행하세요.")
        user, user_groups = agent_account(ask("agent_user"))
        group, my_groups = shared_group(ask("shared_group"))
        if (user.pw_uid in {0, os.geteuid()} or group.gr_gid not in my_groups
                or group.gr_gid not in user_groups):
            raise ValueError("서로 다른 계정과 두 계정이 공유하는 그룹을 확인하세요.")
        if group.gr_gid == 0:
            raise ValueError("에이전트 그룹은 root 그룹을 사용할 수 없습니다.")

    with step("설치 유형과 네트워크", "표시된 값 중 하나를 그대로 입력하세요."):
        flavor = ask("layout")
        if flavor not in LAYOUTS:
            raise ValueError("설치 유형을 지정하세요.")
        network = ask("network")
        if network not in TEST_CHAINS | {"mainnet"}:
            raise ValueError("지원하는 네트워크를 선택하세요.")

    home = Path.home()
    roots = lnd_roots(flavor, home)
    nothing = "아무 파일도 만들지 않았습니다. "
    with step("노드 확인", nothing + "LND·Core 주소와 인증서, 권한 파일 경로, 네트워크 답을 고친 뒤 다시 실행하세요."):
        print("StartOS에서 실행할 때는 서비스에서 내려받은 TLS 인증서와 명시적인 로컬 RPC 주소를 사용하세요."
              if flavor == "start9" else "노드 파일 후보가 표시되어도 실제 경로를 입력하세요.")
        cert = ask.path("lnd_tls_cert", [root / "tls.cert" for root in roots])
        if network == "mainnet":
            print("운영자 권한으로 아래 명령을 실행해 진단 전용 매커룬을 준비하세요.")
            print(mainnet_read_command(cert))
            bootstrap = ask.path("lnd_read_macaroon")
        else:
            bootstrap = ask.path("lnd_admin_macaroon",
                                 [root / f"data/chain/bitcoin/{network}/admin.macaroon"
                                  for root in roots])
        lnd_url = endpoint(ask("lnd_rest_url"), "https")
        core_url = endpoint(ask("core_rpc_url"), "http")
        core_roots = (home / ".bitcoin", home / "umbrel/app-data/bitcoin/data/bitcoin",
                      home / "umbrel/app-data/bitcoin-knots/data/bitcoin", Path("/data"))
        cookie_net = Path() if network == "mainnet" else Path(network)
        core_probe = ask.path("core_credential",
                              [root / cookie_net / ".cookie" for root in core_roots])
        if network in TEST_CHAINS:
            hidden_from_agent(bootstrap, user, user_groups)
        hidden_from_agent(core_probe, user, user_groups)
        probe = Lnd(lnd_url, cert, bootstrap)
        raw = bootstrap.read_bytes()
        if network == "mainnet":
            try:
                assert_read_only(raw)
            except ValueError:
                raise ValueError("기본 readonly.macaroon 대신 안내한 진단 전용 매커룬을 지정하세요.") from None
        info = probe._request("GET", READS["GetInfo"], raw, operation="GetInfo")
        core_chain = Core(core_url, core_probe).read("getblockchaininfo")["chain"]
        if (info.get("chains") != [{"chain": "bitcoin", "network": network}]
                or core_chain != ("main" if network == "mainnet" else network)):
            raise ValueError("두 노드에서 선택한 네트워크를 확인하지 못했습니다.")

    with step("폴더 확인", nothing + "이미 있는 폴더와 스킬은 덮어쓰지 않습니다. 기존 설치는 "
              "nrk doctor --config <에이전트 폴더>/agent.json으로 점검하고, 새로 설치하려면 "
              "다른 새 폴더를 지정하세요."):
        agent = ask.path("agent_dir")
        owner = ask.path("owner_dir")
        if agent == owner or agent in owner.parents or owner in agent.parents:
            raise ValueError("운영자와 에이전트용으로 서로 다른 새 폴더를 지정하세요.")
        if agent.exists() or owner.exists():
            raise ValueError("지정한 설정 폴더가 이미 있습니다.")
        skill_root = ask.path("skill_root")
        skill_dir = skill_root / "nrk-node-repair"
        if skill_dir.exists():
            raise ValueError("기존 스킬을 보존했습니다.")

    grpc = lncli = None
    if network in TEST_CHAINS:
        with step("실행기 연결", nothing + "LND gRPC 주소와 lncli 경로를 확인한 뒤 다시 실행하세요."):
            grpc = ask("lnd_grpc")
            endpoint("https://" + grpc, "https")
            lncli = shutil.which(ask("lncli", [Path(path) for path in
                                               filter(None, [shutil.which("lncli")])]))
            if not lncli:
                raise ValueError("실행할 lncli를 찾지 못했습니다.")
            lncli_probe(lncli, grpc, network, cert, bootstrap, info.get("identity_pubkey"))

    made = [owner, agent, skill_dir]
    with step("설정 파일과 권한 발급", "이번 실행이 만들었을 수 있는 폴더("
              + ", ".join(map(str, made)) + ")를 운영자가 확인해 치운 뒤 같은 답으로 다시 실행하세요."):
        return write_profiles(network, flavor, user, group, cert, raw, bootstrap, lnd_url,
                              core_url, agent, owner, skill_dir, grpc, lncli)


def write_profiles(network, flavor, user, group, cert, raw, bootstrap, lnd_url, core_url,
                   agent, owner, skill_dir, grpc, lncli):
    owner.mkdir(mode=0o700)
    agent.mkdir(mode=0o700)
    os.chown(agent, -1, group.gr_gid)
    agent.chmod(0o750)
    shared_cert = agent / "lnd-tls.cert"
    put(shared_cert, cert.read_bytes(), gid=group.gr_gid)
    lnd_read = agent / "lnd-read.macaroon"
    if network == "mainnet":
        put(lnd_read, raw, gid=group.gr_gid)
    else:
        baked_read = owner / "lnd-read.macaroon"
        bakery(lncli, grpc, network, cert, bootstrap, baked_read,
               {("uri", "/lnrpc.Lightning/" + method) for method in READS})
        assert_read_only(baked_read.read_bytes())
        put(lnd_read, baked_read.read_bytes(), gid=group.gr_gid)
        bakery(lncli, grpc, network, cert, bootstrap, owner / "executor.macaroon",
               EXECUTOR_PERMISSIONS)

    suffix = secrets.token_hex(6)
    core_read, core_snippet = core_profile(f"nrk-read-{suffix}", "getblockchaininfo,getnetworkinfo")
    put(agent / "core-read", core_read, gid=group.gr_gid)
    profile = {"network": network, "layout": flavor,
               "lnd": {"url": lnd_url, "cert": str(shared_cert), "read_mac": str(lnd_read)},
               "core": {"url": core_url, "credential": str(agent / "core-read")}}
    socket_path = agent / AGENT_SOCKET
    if network in TEST_CHAINS:
        # The agent folder is group-shared, so the agent account can reach this socket.
        profile["agent_socket"] = str(socket_path)
    config_path = agent / "agent.json"
    put(config_path, json.dumps(profile, indent=2), gid=group.gr_gid)
    if network in TEST_CHAINS:
        core_write, write_snippet = core_profile(f"nrk-executor-{suffix}", "setnetworkactive")
        put(owner / "core-executor", core_write)
        core_snippet += write_snippet
        profile["lnd"].update(admin_mac=str(owner / "executor.macaroon"), grpc=grpc, lncli=lncli)
        profile["core"]["owner_credential"] = str(owner / "core-executor")
        profile["agent_uid"] = user.pw_uid
        put(owner / "executor.json", json.dumps(profile, indent=2))
    put(owner / "core-rpc.conf", "rpcwhitelistdefault=0\n" + core_snippet)
    mcp = {"mcpServers": {"nrk": {"command": "nrk-mcp", "args": [],
                                 "env": {"NRK_CONFIG": str(config_path)}}}}
    for client in ("claude-code", "gemini-cli"):
        put(agent / f"{client}.json", json.dumps(mcp, indent=2), gid=group.gr_gid)
    codex = '[mcp_servers.nrk]\ncommand = "nrk-mcp"\n[mcp_servers.nrk.env]\n'
    put(agent / "codex.toml", codex + f"NRK_CONFIG = {json.dumps(str(config_path))}\n",
        gid=group.gr_gid)
    skill_dir.mkdir(parents=True)
    put(skill_dir / "SKILL.md", files("nrk").joinpath("agent-skill.md").read_bytes())
    os.chown(skill_dir / "SKILL.md", -1, group.gr_gid)
    (skill_dir / "SKILL.md").chmod(0o640)
    print("생성한 Core 설정 조각을 운영자가 적용한 뒤 에이전트 계정에서 진단을 확인하세요.")
    print(f"nrk --config {shlex.quote(str(config_path))} diagnose")
    owner_args = ""
    if network in TEST_CHAINS:
        owner_args = f" --owner-config {shlex.quote(str(owner / 'executor.json'))}"
    print(f"nrk doctor --config {shlex.quote(str(config_path))}{owner_args}")
    if network in TEST_CHAINS:
        print("실행기 설정의 registered_peer에 운영자가 확인한 상대 주소를 등록할 수 있습니다.")
        print(f"nrk-executor --config {shlex.quote(str(owner / 'executor.json'))}"
              f" --state {shlex.quote(str(owner))} --agent-uid {user.pw_uid}"
              f" --agent-socket {shlex.quote(str(socket_path))}")
    return {"agent_config": config_path,
            "owner_config": owner / "executor.json" if network in TEST_CHAINS else None}
