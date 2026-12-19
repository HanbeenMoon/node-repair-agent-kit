"""Regtest bootstrap adapted from kkureomi/lab/start.sh. Own Popen handles only."""
import base64
import shlex
import json
import logging
import os
import secrets
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from nrk.install import mainnet_read_command, put
from nrk.payment import Terms, issue_grant, run_case
from nrk.repair import build_card, execute_proposal, faults, propose, self_repair
from nrk.rpc import Lnd, RPCError

from nrk.demo.lab import command, eventually, lab as disposable_lab

LOG = logging.getLogger("nrk.e2e")


@pytest.fixture
def lab():
    with disposable_lab() as fixture:
        yield fixture


@pytest.mark.e2e
def test_repair_and_pay(lab, monkeypatch):
    root, btc, a, b, cli_a, address, core = lab
    invoice_hash = None
    owner = Lnd.owner

    def observe_invoice(self, method, path, body=None):
        nonlocal invoice_hash
        if self == b and path == "/v2/invoices/hodl":
            invoice_hash = body["hash"]
        return owner(self, method, path, body)

    monkeypatch.setattr(Lnd, "owner", observe_invoice)

    def report(event):
        LOG.info(event)
        if event.startswith("삯이 잠겼습니다."):
            assert invoice_hash is not None
            # The helper has the invoice hash. Presenting it as the secret fails,
            # and the real invoice still reports ACCEPTED after that attempt.
            with pytest.raises(RPCError):
                b.owner("POST", "/v2/invoices/settle", {"preimage": invoice_hash})
            digest = base64.b64decode(invoice_hash).hex()
            assert b.owner("GET", f"/v1/invoice/{digest}")["state"] == "ACCEPTED"
            LOG.info("helper could not settle the accepted invoice with the hash alone")

    point = a.read("ListChannels")["channels"][0]["channel_point"]
    peer = address.split("@")[0]
    with pytest.raises(RPCError):
        core._call(core.credential, "setnetworkactive", (False,))
    btc("setnetworkactive", "false")
    assert self_repair(a, core, root, show=LOG.info) == ["enable_core_network"]
    assert not core.read("getnetworkinfo")["networkactive"]
    self_repair(a, core, root, apply=True, show=lambda _: None)
    assert core.read("getnetworkinfo")["networkactive"]
    LOG.info("Core read-only RPC refused write; dry run preserved fault; Core network restored")

    def disconnect():
        cli_a("disconnect", peer)
        eventually(lambda: a.read("ListChannels")["channels"][0]["active"] is False)

    disconnect()
    assert self_repair(a, core, root, trusted_peer=address, apply=True, show=lambda _: None) == [
        "reconnect_peer"]
    eventually(lambda: a.read("ListChannels")["channels"][0]["active"])
    assert len(list(root.glob("channel-*.backup"))) == 1
    LOG.info("known disconnected peer reconnected after backup")
    disconnect()
    assert "ln.channels_inactive" in faults(a, core)
    log = root / "fixture.log"
    log.write_text("Disconnected from peer fake.onion 10.12.0.5 SEED-FIXTURE macaroon=SECRET")
    card = build_card(a, core, "ln.channels_inactive", logs=(log,))
    encoded = json.dumps(card)
    proposal = propose(card)
    assert execute_proposal(card, proposal, a, core, root, registered_peer=address,
                            approve=lambda _: False) is False
    assert not a.read("ListChannels")["channels"][0]["active"]
    with pytest.raises(ValueError, match="읽기 전용"):
        replace(a, read_mac=a.admin_mac).read("GetInfo")

    grant = root / "case.macaroon"
    grant_id = issue_grant(a, grant, 120)
    scoped = replace(a, read_mac=grant, admin_mac=None)
    try:
        assert scoped.read("GetInfo", helper=True)["chains"][0]["network"] == "regtest"
        macaroon = grant.read_bytes()
        sensitive = (
            "fake.onion", "10.12.0.5", "SECRET", peer,
            a.read("GetInfo")["identity_pubkey"], point, point.split(":")[0],
            address.split("@")[1], macaroon.hex(), base64.b64encode(macaroon).decode(),
        )
        if any(value in encoded for value in sensitive):
            pytest.fail("Case card contains a private value", pytrace=False)

        denied_calls = (
            ("GET", "/v1/payments", None),
            ("GET", "/v1/invoices", None),
            ("GET", "/v1/peers", None),
            ("POST", "/v1/invoices", {"value": "1"}),
            ("POST", "/v1/peers", {"addr": {"pubkey": peer, "host": address.split("@")[1]}}),
            ("POST", "/v1/channels", {"node_pubkey_string": peer, "local_funding_amount": "20000"}),
        )
        with scoped._client(macaroon) as client:
            for method, path, body in denied_calls:
                response = client.request(method, path, json=body)
                if response.is_success:
                    pytest.fail(f"LND allowed {method} {path} with the case grant", pytrace=False)
                error = response.json()
                if not isinstance(error, dict) or "permission denied" not in str(
                    error.get("message", error.get("error", ""))
                ).lower():
                    pytest.fail(f"LND did not deny permission for {method} {path}", pytrace=False)
        LOG.info("case card redacted; LND denied three private reads and three writes")
        outcome = run_case(card, proposal, Terms(card["case_id"], point, 1000, 20), a, core, b,
                           root, registered_peer=address, approve=lambda _: True, report=report)
        assert outcome == "SETTLED"
    finally:
        a.revoke(grant_id)
    with pytest.raises(RPCError) as revoked:
        scoped.read("GetInfo", helper=True)
    assert revoked.value.status is not None
    LOG.info("LND rejected the revoked grant")

    short = root / "expires.macaroon"
    short_id = issue_grant(a, short, 2)
    try:
        expiring = replace(scoped, read_mac=short)
        expiring.read("GetInfo", helper=True)

        def expired():
            try:
                expiring.read("GetInfo", helper=True)
            except RPCError as error:
                return error.status is not None
            return False

        eventually(expired, 6)
    finally:
        a.revoke(short_id)
    LOG.info("LND rejected the expired grant")

    cli_a("openchannel", "--node_key", peer, "--local_amt", "100000")
    pending = eventually(lambda: a.read("PendingChannels")["pending_open_channels"])
    pending_point = pending[0]["channel"]["channel_point"]
    card = build_card(a, core, "ln.pending_open")
    assert run_case(card, propose(card), Terms(card["case_id"], pending_point, 1000, 4),
                    a, core, b, root, registered_peer=address, approve=lambda _: True,
                    report=report) == "CANCELED"


@pytest.mark.e2e
def test_executor_gateway_processes(lab):
    """Real LND and Core behind the executor; helper knows only HTTP and its token."""
    import sys

    import httpx

    from nrk.executor import EXECUTOR_PERMISSIONS, serve

    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from nrk.permissions import assert_read_only

    root, btc, lnd, _, cli, address, core = lab
    state = root / "executor"
    state.mkdir(mode=0o700)
    restricted = state / "executor.macaroon"
    cli("bakemacaroon", f"--save_to={restricted}",
        *(f"{entity}:{action}" for entity, action in sorted(EXECUTOR_PERMISSIONS)))
    restricted.chmod(0o600)
    settings = state / "executor.json"
    executor_core = replace(core, owner_credential=root / "core-executor")
    profile = {
        "lnd": {"url": lnd.url, "cert": str(lnd.cert), "read_mac": str(lnd.read_mac),
                "admin_mac": str(restricted), "grpc": lnd.grpc, "lncli": lnd.lncli},
        "core": {"url": core.url, "credential": str(core.credential),
                 "owner_credential": str(executor_core.owner_credential)},
        "registered_peer": address,
    }
    uid = 65534 if os.getuid() != 65534 else 65533
    args = SimpleNamespace(config=settings, state=state, agent_uid=uid)
    put(settings, json.dumps(profile))
    with pytest.raises(RPCError) as unrelated_rpc:
        executor_core._call(executor_core.owner_credential, "getblockcount", ())
    assert unrelated_rpc.value.status == 403

    admin = state / "admin.macaroon"
    put(admin, lnd.admin_mac.read_bytes())
    profile["lnd"]["admin_mac"] = str(admin)
    settings.write_text(json.dumps(profile))
    with pytest.raises(ValueError, match="지정된 작업 전용"):
        serve(args)
    profile["lnd"]["admin_mac"] = str(restricted)
    settings.write_text(json.dumps(profile))
    for credential in (restricted, executor_core.owner_credential):
        for mode in (0o640, 0o604):
            credential.chmod(mode)
            try:
                with pytest.raises(ValueError, match="운영자만"):
                    serve(args)
            finally:
                credential.chmod(0o600)
    LOG.info("stock LND admin and group/other-readable executor credentials rejected")

    if os.environ.get("NRK_TEST_CROSS_UID") == "1":
        # Open directory descriptors before dropping privileges to check the file
        # modes even when the checkout's parent directories are private.
        command(["sudo", "-n", sys.executable, "-c", """
import os
import sys

uid = int(sys.argv[1])
paths = sys.argv[2:]
files = [(os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY),
          os.path.basename(path)) for path in paths]
os.setgroups([])
os.setgid(uid)
os.setuid(uid)
for fd, name in files:
    try:
        os.close(os.open(name, os.O_RDONLY, dir_fd=fd))
    except PermissionError:
        continue
    raise AssertionError("agent could open an executor credential")
""", str(uid), restricted, executor_core.owner_credential])
        LOG.info("separate non-privileged UID denied both executor credentials")

    # Use the wizard's command arguments against disposable LND on regtest.
    stock_read = lnd.admin_mac.with_name("readonly.macaroon")
    with pytest.raises(ValueError, match="읽기 전용"):
        assert_read_only(stock_read.read_bytes())
    diagnosis = state / "diagnosis.macaroon"
    permission_args = shlex.split(mainnet_read_command(lnd.cert))[5:]
    cli("bakemacaroon", f"--save_to={diagnosis}", *permission_args)
    assert_read_only(diagnosis.read_bytes())
    diagnosis_node = replace(lnd, read_mac=diagnosis)

    cli("openchannel", "--node_key", address.split("@")[0], "--local_amt", "100000")
    eventually(lambda: lnd.read("PendingChannels")["pending_open_channels"])
    cli("disconnect", address.split("@")[0])
    eventually(lambda: not lnd.read("ListChannels")["channels"][0]["active"])
    bin_dir = Path(sys.executable).parent
    with subprocess.Popen(
        [bin_dir / "nrk-executor", "--config", settings, "--state", state,
         "--agent-uid", str(uid),
         "--gateway-port", "0", "--approval-port", "0"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    ) as daemon:
        try:
            import select

            assert select.select([daemon.stdout], [], [], 10)[0], "executor did not start"
            ready = json.loads(daemon.stdout.readline())
            gateway = f"http://127.0.0.1:{ready['gateway_port']}"
            approval = f"http://127.0.0.1:{ready['approval_port']}"

            def operator(op, **fields):
                response = subprocess.run(
                    [bin_dir / "nrk-control", state / "control.sock"],
                    input=json.dumps({"op": op, **fields}), capture_output=True, text=True, timeout=30,
                )
                if response.returncode:
                    pytest.fail(f"operator {op} failed", pytrace=False)
                return json.loads(response.stdout)

            case = operator("open", seconds=120)
            token_file = root / "helper-token"
            token_file.touch(mode=0o600)
            token_file.write_text(case["token"])
            proposal_file = root / "proposal.json"

            def helper(action, proposal=None):
                args = [bin_dir / "nrk", "helper", gateway, token_file, action]
                if proposal is not None:
                    proposal_file.write_text(json.dumps(proposal))
                    args.extend(["--proposal", proposal_file])
                return subprocess.run(args, capture_output=True, text=True, timeout=15)

            getinfo = diagnosis_node.read("GetInfo")
            channels = diagnosis_node.read("ListChannels")["channels"]
            pending = diagnosis_node.read("PendingChannels")
            assert pending["pending_open_channels"]
            points = [row["channel_point"] for row in channels]
            points += [row["channel"]["channel_point"] for rows in pending.values()
                       if isinstance(rows, list) for row in rows]
            uri_hosts = [urlsplit("//" + uri.rsplit("@", 1)[-1]).hostname
                         for uri in getinfo.get("uris", [])]
            assert uri_hosts
            peer_key, peer_endpoint = address.split("@")
            sensitive = {getinfo["identity_pubkey"], peer_key, peer_endpoint,
                         urlsplit("//" + peer_endpoint).hostname, *uri_hosts,
                         *points, *(point.split(":")[0] for point in points)}

            def no_identifiers(response):
                if any(value and value in response.text for value in sensitive):
                    pytest.fail("gateway exposed a private identifier", pytrace=False)

            reads = {}
            with httpx.Client(base_url=gateway, trust_env=False) as client:
                for action in ("GetInfo", "ListChannels", "PendingChannels"):
                    response = client.get(f"/read/{action}",
                                          headers={"Authorization": f"Bearer {case['token']}"})
                    assert response.status_code == 200
                    no_identifiers(response)
                    reads[action] = response.json()
                    denied = client.get(f"/read/{action}")
                    assert denied.status_code == 403
                    no_identifiers(denied)
            channel = reads["ListChannels"]["channels"][0]
            assert channel["active"] is False
            assert reads["PendingChannels"]["pending_open_channels"]
            assert json.loads(helper("ListChannels").stdout)["channels"][0] == channel
            assert helper("propose", {"case_id": case["case_id"], "template": "force_close",
                                      "params": {}, "rationale": "unsafe"}).returncode == 1
            assert helper("propose", {"case_id": case["case_id"], "template": "reconnect_peer",
                                      "params": {"peer": channel["peer"]},
                                      "rationale": "등록된 상대와 연결이 끊어졌습니다."}).returncode == 0
            case_id = case["case_id"]
            url = f"{approval}/approve/{case_id}"
            with httpx.Client(trust_env=False) as browser:
                assert browser.get(url).status_code == 403
                challenged = operator("prepare", case_id=case_id)
                view = browser.get(url)
                assert "연결은 운영자가 끊을 수 있습니다" in view.text
                if any(value in view.text for value in (challenged["code"], *address.split("@"))):
                    pytest.fail("approval page exposed a private value", pytrace=False)
                assert browser.post(url, data={"code": "incorrect"}).status_code == 403
                assert not lnd.read("ListChannels")["channels"][0]["active"]
                assert browser.post(url, data={"code": challenged["code"]}).status_code == 200
                assert browser.post(url, data={"code": challenged["code"]}).status_code == 403
            eventually(lambda: lnd.read("ListChannels")["channels"][0]["active"])
            # A new proposal is refused while the approved one is still being re-checked.
            eventually(lambda: any(row["id"] == case_id and row["step"] == "resolved"
                                   for row in operator("pending")))
            btc("setnetworkactive", "false")
            assert helper("propose", {"case_id": case_id, "template": "enable_core_network",
                                      "params": {}, "rationale": "네트워크를 다시 켭니다."}).returncode == 0
            core_approval = operator("prepare", case_id=case_id)
            with httpx.Client(trust_env=False) as browser:
                assert browser.post(url, data={"code": core_approval["code"]}).status_code == 200
            assert core.read("getnetworkinfo")["networkactive"]
            operator("revoke", case_id=case_id)
            assert helper("ListChannels").returncode == 1
            with httpx.Client(base_url=gateway, trust_env=False,
                              headers={"Authorization": f"Bearer {case['token']}"}) as client:
                for action in ("GetInfo", "ListChannels", "PendingChannels"):
                    denied = client.get(f"/read/{action}")
                    assert denied.status_code == 403
                    no_identifiers(denied)
            log = (state / "audit.jsonl").read_text()
            if any(value in log for value in (case["token"], challenged["code"], core_approval["code"], address)):
                pytest.fail("audit contains private data", pytrace=False)
            assert '"result": "executed"' in log
            assert '"result": "revoked"' in log
            LOG.info("gateway redaction, private approval, reconnect, Core whitelist and revocation verified")
        finally:
            if daemon.poll() is None:
                daemon.terminate()


@pytest.mark.e2e
def test_signed_hold_local_receiver_cancellation_after_payer_exit(lab):
    import multiprocessing

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from nrk.agreement import Agreement, HoldJournal
    from nrk.payment import recover_hold

    root, _, lnd, receiver, cli, address, core = lab
    cli("openchannel", "--node_key", address.split("@")[0], "--local_amt", "100000")
    pending = eventually(lambda: lnd.read("PendingChannels")["pending_open_channels"])
    card = build_card(lnd, core, "ln.pending_open")
    proposal = propose(card)
    terms = Terms(card["case_id"], pending[0]["channel"]["channel_point"], 1000, 20)
    owner_key, helper_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    public_keys = owner_key.public_key(), helper_key.public_key()
    payload = Agreement.payload(terms, proposal, *public_keys)
    agreement = Agreement(owner_key.sign(payload), helper_key.sign(payload))
    with pytest.raises(ValueError, match="서명"):
        agreement.verify(replace(terms, sats=1001), proposal, *public_keys)

    journal_key = secrets.token_bytes(32)
    context = multiprocessing.get_context("fork")
    read_end, write_end = context.Pipe(duplex=False)

    def payment_worker():
        def report(event):
            if event.startswith("삯이 잠겼습니다."):
                write_end.send(True)
                # Keep the owner inside the accepted window until the test kills it.
                context.Event().wait()

        run_case(card, proposal, terms, lnd, core, receiver, root, registered_peer=address,
                 approve=lambda _: True, report=report, agreement=agreement,
                 signing_keys=public_keys, journal=HoldJournal(root, journal_key))

    payment = context.Process(target=payment_worker)
    payment.start()
    write_end.close()
    try:
        assert read_end.poll(25) and read_end.recv(), "hold was not accepted"
        payment.kill()
        payment.join(10)
        assert payment.exitcode is not None
        journal = HoldJournal(root, journal_key)
        record = journal.path(terms.case_id)
        assert record.stat().st_mode & 0o777 == 0o600
        if terms.channel_point.encode() in record.read_bytes():
            pytest.fail("hold record is not encrypted", pytrace=False)
        _, payment_hash = journal.pending(terms.case_id)
        assert receiver.owner("GET", f"/v1/invoice/{payment_hash.hex()}")["state"] == "ACCEPTED"
        assert recover_hold(receiver, journal, terms.case_id) == "CANCELED"
        assert recover_hold(receiver, journal, terms.case_id) == "CANCELED"
        LOG.info("dual-signed terms verified; local receiver canceled after payer exit using the retained test journal key")
    finally:
        read_end.close()
        if payment.is_alive():
            payment.kill()
        payment.join(10)
