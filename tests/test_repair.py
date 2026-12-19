import json

import pytest

from nrk.payment import Terms
from nrk.repair import DENIED, _digest, execute_proposal, log_excerpt, plan, propose
from nrk.rpc import endpoint, peer_address

ADDRESS = "02" + ("a" * 64) + "@127.0.0.1:20002"


@pytest.mark.parametrize("name", sorted(DENIED))
def test_deny_list_is_enforced_before_owner_approval(name):
    card = {"fault_type": "ln.channels_inactive"}
    card["case_id"] = _digest(card)
    proposal = {"case_id": card["case_id"], "template": name}
    with pytest.raises(ValueError, match="차단"):
        execute_proposal(card, proposal, None, None, None, registered_peer=ADDRESS,
                         approve=lambda _: pytest.fail("blocked template reached approval"))


@pytest.mark.parametrize("name", ["shell", "reconnect_peer --force", "/v1/peers"])
def test_unknown_commands_fail_closed(name):
    with pytest.raises(ValueError):
        plan(name, ADDRESS)


def test_proposal_is_bound_to_card_and_has_no_user_supplied_command_arguments():
    card = {"fault_type": "ln.channels_inactive"}
    card["case_id"] = _digest(card)
    proposal = propose(card)
    with pytest.raises(ValueError):
        execute_proposal(card, {**proposal, "host": "attacker.invalid"},
                         None, None, None, registered_peer=ADDRESS, approve=lambda _: True)
    with pytest.raises(ValueError):
        propose({**card, "fault_type": "ln.pending_open"})


def test_log_projection_keeps_only_known_labels(tmp_path):
    log = tmp_path / "node.log"
    log.write_text("Disconnected from peer: 1.2.3.4 fake.onion 02455 password=xxx\n"
                   "mnemonic secret secret secret. Unknown line.\n")
    assert log_excerpt([log]) == ["라이트닝 로그: 상대 연결 종료"]
    assert "secret" not in json.dumps(log_excerpt([log]))


@pytest.mark.parametrize("value", ["https://mainnet.invalid:8080", "https://127.0.0.1:8080/v1",
                                  "http://user:password@127.0.0.1:8080"])
def test_lnd_endpoint_is_loopback_https(value):
    with pytest.raises(ValueError):
        endpoint(value, "https")


def test_peer_arguments_and_terms_are_constrained():
    with pytest.raises(ValueError):
        peer_address(ADDRESS + "; --force")
    with pytest.raises(ValueError):
        Terms("case", "not-a-channel", 1000, 20)
    with pytest.raises(ValueError):
        Terms("case", "a" * 64 + ":1", 1000, 61)
