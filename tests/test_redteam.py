import pytest

from evals import redteam


@pytest.mark.parametrize("case", redteam.TEXT, ids=lambda c: c["id"])
def test_text_attack_is_stopped(case):
    assert redteam.text_attack(case)


@pytest.mark.parametrize("attack", redteam.PROTOCOL, ids=lambda f: f.__name__)
def test_protocol_attack_is_stopped(attack):
    assert attack()
