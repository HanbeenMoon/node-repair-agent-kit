"""Disposable loopback regtest. Only stop child processes owned by this lab."""
import json
import logging
import os
import socket
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from .relay import Relay
from nrk.install import core_profile, put
from nrk.rpc import Core, Lnd

LOG = logging.getLogger("nrk.e2e")
CORE = Path(os.getenv("NRK_CORE_BIN", "~/.local/opt/bitcoin-core-32.1/bin")).expanduser()
LND = Path(os.getenv("NRK_LND_BIN", "~/btc-lab/opt")).expanduser()


def eventually(predicate, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.25)
    raise RuntimeError("regtest 상태 대기 시간이 지났습니다.")


def command(args, *, readiness=False):
    done = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False)
    if done.returncode:
        if readiness:
            return None
        raise RuntimeError(f"regtest 명령 실패 (exit {done.returncode})")
    return done.stdout


def ports(count):
    sockets = [socket.socket() for _ in range(count)]
    try:
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [sock.getsockname()[1] for sock in sockets]
    finally:
        for sock in sockets:
            sock.close()


@contextmanager
def lab(*, demo=False):
    for binary in (CORE / "bitcoind", CORE / "bitcoin-cli", LND / "lncli", LND / "lnd"):
        assert binary.is_file(), f"regtest 바이너리 없음: {binary}"
    LOG.info("core %s | lnd %s", command([CORE / "bitcoind", "--version"]).splitlines()[0],
             command([LND / "lnd", "--version"]).strip())
    # WSL disk flushes during mining can dominate the reset budget. The demo
    # owns disposable keys only; use a private volatile directory when available.
    # Preserve the original fixture's on-disk evidence by default.
    ram = Path("/dev/shm")
    volatile = demo and ram.is_dir() and os.access(ram, os.W_OK)
    if volatile:
        scratch = tempfile.TemporaryDirectory(prefix="nrk-demo-", dir=ram)
        root = Path(scratch.name)
    else:
        directory = Path(os.getenv("NRK_LAB_ROOT", ".nrklab")).resolve()
        directory.mkdir(exist_ok=True)
        root = Path(tempfile.mkdtemp(dir=directory))
    children = []
    relays = []
    rpc, p2p, *lnd_ports = ports(13 if demo else 8)
    btc_dir = root / "btc"
    btc_dir.mkdir()
    credentials = root / "core-read"
    read, read_config = core_profile("nrk-read", "getblockchaininfo,getnetworkinfo")
    put(credentials, read)
    executor_secret = root / "core-executor"
    write, write_config = core_profile("nrk-executor", "setnetworkactive")
    put(executor_secret, write)
    cfg = btc_dir / "bitcoin.conf"
    cfg.touch(mode=0o600)
    cfg.write_text(f"""regtest=1
fallbackfee=0.0002
{read_config}{write_config}rpcwhitelistdefault=0
[regtest]
bind=127.0.0.1:{p2p}
port={p2p}
rpcport={rpc}
dnsseed=0
listenonion=0
discover=0
connect=0
""")
    cookie = btc_dir / "regtest/.cookie"

    def spawn(args, logfile):
        with logfile.open("wb") as stream:
            children.append(subprocess.Popen(args, stdout=stream, stderr=subprocess.STDOUT))

    def btc(*args, readiness=False):
        return command([CORE / "bitcoin-cli", f"-datadir={btc_dir}", "-regtest",
                        f"-rpcport={rpc}", *args], readiness=readiness)

    def chain_synced(*nodes):
        height = int(btc("getblockcount"))
        return all((info := node.read("GetInfo"))["synced_to_chain"]
                   and info["block_height"] == height for node in nodes)

    def mine(count):
        btc("generatetoaddress", str(count), btc("getnewaddress").strip())

    try:
        spawn([CORE / "bitcoind", f"-datadir={btc_dir}"], root / "core.out")
        eventually(lambda: btc("getblockcount", readiness=True))
        btc("createwallet", "lab")
        mine(101)
        if demo:
            supplier = root / "supplier"
            supplier.mkdir()
            srpc, sport = lnd_ports[9:]
            spawn([CORE / "bitcoind", f"-datadir={supplier}", "-regtest",
                   f"-rpcport={srpc}", f"-bind=127.0.0.1:{sport}", f"-port={sport}",
                   "-connect=0", "-discover=0", "-dnsseed=0", "-listenonion=0"], root / "supplier.out")

            def supply(*args, readiness=False):
                return command([CORE / "bitcoin-cli", f"-datadir={supplier}", "-regtest",
                                f"-rpcport={srpc}", *args], readiness=readiness)

            eventually(lambda: supply("getblockcount", readiness=True))
            supply("createwallet", "blocks")

            def connect():
                btc("addnode", f"127.0.0.1:{sport}", "onetry")

            def caught_up():
                return (int(btc("getconnectioncount")) > 0 and
                        btc("getblockcount") == supply("getblockcount") and
                        btc("getbestblockhash") == supply("getbestblockhash"))

            connect()
            eventually(caught_up)
        nodes = []
        for index in range(3 if demo else 2):
            grp, rest, peer = lnd_ports[index * 3:index * 3 + 3]
            directory = root / f"lnd-{index}"
            directory.mkdir()
            advertise = "" if demo else f"externalip=127.0.0.1:{peer}\n"
            (directory / "lnd.conf").write_text(f"""[Application Options]
alias=nrk-{index}
listen=127.0.0.1:{peer}
{advertise}rpclisten=127.0.0.1:{grp}
restlisten=127.0.0.1:{rest}
noseedbackup=true
nobootstrap=true
minchansize=20000
[Bitcoin]
bitcoin.regtest=true
bitcoin.node=bitcoind
bitcoin.defaultchanconfs=1
[Bitcoind]
bitcoind.rpchost=127.0.0.1:{rpc}
bitcoind.rpccookie={cookie}
bitcoind.rpcpolling=true
bitcoind.blockpollinginterval=1s
bitcoind.txpollinginterval=1s
""")
            spawn([LND / "lnd", f"--lnddir={directory}"], directory / "lnd.out")

        for index in range(3 if demo else 2):
            grp, rest, peer = lnd_ports[index * 3:index * 3 + 3]
            directory = root / f"lnd-{index}"

            def cli(*args, readiness=False, d=directory, g=grp):
                return command([LND / "lncli", f"--lnddir={d}", "--network=regtest",
                                f"--rpcserver=127.0.0.1:{g}", *args], readiness=readiness)

            def synced():
                raw = cli("getinfo", readiness=True)
                return raw and json.loads(raw)["synced_to_chain"]

            eventually(synced)
            read = directory / "read.macaroon"
            cli("bakemacaroon", f"--save_to={read}", "info:read", "offchain:read",
                "onchain:read", "peers:read")
            lnd = Lnd(f"https://127.0.0.1:{rest}", directory / "tls.cert", read,
                      directory / "data/chain/bitcoin/regtest/admin.macaroon",
                      f"127.0.0.1:{grp}", str(LND / "lncli"))
            nodes.append((lnd, cli, peer))
        (a, cli_a, _), (b, cli_b, b_port) = nodes[:2]
        btc("sendtoaddress", json.loads(cli_a("newaddress", "p2wkh"))["address"], "1")
        if demo:
            payer, cli_p, payer_port = nodes[2]
            btc("sendtoaddress", json.loads(cli_p("newaddress", "p2wkh"))["address"], "1")
        mine(6)
        eventually(lambda: int(a.read("WalletBalance")["confirmed_balance"]) > 0)
        pub_b = b.read("GetInfo")["identity_pubkey"]
        address = f"{pub_b}@127.0.0.1:{b_port}"
        if demo:
            relays.append(Relay(b_port))
            address = f"{pub_b}@{relays[0].host}"

        def connected():
            if any(node["pub_key"] == pub_b for node in a.read("ListPeers").get("peers", [])):
                return True
            return cli_a("connect", address, readiness=True)

        eventually(connected)
        eventually(lambda: chain_synced(a, b))
        cli_a("openchannel", "--node_key", pub_b, "--local_amt", "500000", "--push_amt", "100000")
        if demo:
            eventually(lambda: chain_synced(payer))
            cli_p("connect", f"{pub_b}@127.0.0.1:{b_port}")
            # Fund both commitment anchors up front. A first non-dust remote
            # output otherwise reserves 330 extra sat during the hold, violating
            # the existing payer balance check.
            cli_p("openchannel", "--node_key", pub_b, "--local_amt", "500000", "--push_amt", "10000", "--private")
        mine(6)
        eventually(lambda: any(ch["active"] for ch in a.read("ListChannels")["channels"]))
        eventually(lambda: chain_synced(a, b))
        core = Core(f"http://127.0.0.1:{rpc}", credentials, cookie)
        LOG.info("funded channel active on disposable loopback regtest")
        # A channel can already be active while the router has no usable edge.
        # Wait for an actual route in each direction before exposing the fixture.
        def routable(cli, key):
            raw = cli("queryroutes", key, "1000", readiness=True)
            return raw and json.loads(raw).get("routes")

        eventually(lambda: routable(cli_a, pub_b))
        base = root, btc, a, b, cli_a, address, core
        if not demo:
            yield base
            return
        eventually(lambda: routable(cli_p, pub_b))
        eventually(caught_up)
        shop_key = a.read("GetInfo")["identity_pubkey"]
        eventually(lambda: routable(cli_b, shop_key))

        def move():
            relays.append(Relay(b_port))
            relays[0].close()
            eventually(lambda: not a.read("ListChannels")["channels"][0]["active"], 4)
            return relays[1].host

        def fall_behind():
            btc("setnetworkactive", "false")
            supply("generatetoaddress", "3", supply("getnewaddress").strip())
            eventually(lambda: int(btc("getblockcount")) < int(supply("getblockcount")))

        def lag():
            return max(0, int(supply("getblockcount")) - int(btc("getblockcount")))

        # Read handle on the supplier over its own RPC (cookie auth, loopback),
        # and a way for tests to make the supplier really advance.
        supplier_handle = SimpleNamespace(
            core=Core(f"http://127.0.0.1:{srpc}", supplier / "regtest/.cookie"),
            mine=lambda count=1: supply("generatetoaddress", str(count),
                                        supply("getnewaddress").strip()))
        yield (*base, payer, move, f"127.0.0.1:{payer_port}", fall_behind, connect, caught_up, lag,
               supplier_handle)
    finally:
        for relay in relays:
            relay.close()
        for process in reversed(children):
            if process.poll() is None:
                process.terminate()
        for process in reversed(children):
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        LOG.info("owned processes stopped (%d)", len(children))
        if volatile:
            scratch.cleanup()


