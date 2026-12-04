import pytest

from cms.core.errors import Conflict, PolicyDenied
from cms.services.blockcodes import BlockCodeService


def test_temporary_card_block_then_remove(account, session):
    acc = account["account"].account_id
    card = account["card"].card_id
    service = BlockCodeService(session)

    applied = service.apply(account_id=acc, alias="CARD_TEMP_BLOCK",
                            card_id=card, reason="customer request", actor="ops.one")
    session.refresh(account["card"])
    assert account["card"].card_status == "TEMP_BLOCKED"
    assert "AUTH_ECOM" in service.effective(acc)["restricted_actions"]

    service.remove(applied.applied_block_code_id, reason="done", actor="ops.one")
    session.refresh(account["card"])
    assert account["card"].card_status == "ACTIVATED"
    assert service.effective(acc)["applied"] == []


def test_permanent_block_requires_elevation(account, session):
    with pytest.raises(PolicyDenied):
        BlockCodeService(session).apply(
            account_id=account["account"].account_id, alias="CARD_FRAUD_BLOCK",
            card_id=account["card"].card_id, reason="fraud", actor="ops.one")


def test_permanent_block_is_irrevocable(account, session):
    acc = account["account"].account_id
    service = BlockCodeService(session)
    applied = service.apply(account_id=acc, alias="CARD_FRAUD_BLOCK",
                            card_id=account["card"].card_id, reason="fraud",
                            actor="ops.admin", allow_permanent=True)
    with pytest.raises(PolicyDenied) as exc:
        service.remove(applied.applied_block_code_id, reason="asked", actor="ops.admin")
    assert exc.value.code == "PERMANENT_BLOCK_IRREVOCABLE"


def test_highest_priority_code_is_effective(account, session):
    acc = account["account"].account_id
    service = BlockCodeService(session)
    service.apply(account_id=acc, alias="ACCOUNT_DELINQUENT_B30", reason="dpd 40",
                  actor="system", event="DELINQUENCY")
    service.apply(account_id=acc, alias="ACCOUNT_DELINQUENT_B90", reason="dpd 95",
                  actor="system", event="DELINQUENCY")
    state = service.effective(acc)
    assert state["effective"]["alias"] == "ACCOUNT_DELINQUENT_B90"
    assert len(state["applied"]) == 2


def test_action_check_names_the_blocking_code(account, session):
    acc = account["account"].account_id
    service = BlockCodeService(session)
    assert service.check_action(acc, "AUTH_ECOM")["allowed"] is True
    service.apply(account_id=acc, alias="ACCOUNT_DELINQUENT_B30", reason="dpd",
                  actor="system", event="DELINQUENCY")
    result = service.check_action(acc, "AUTH_ECOM")
    assert result["allowed"] is False
    assert result["denied_by"] == "ACCOUNT_DELINQUENT_B30"


def test_blocked_authorisation_is_refused(account, session):
    from cms.core.errors import Conflict as CoreConflict
    from cms.services.authorisations import AuthorisationService

    acc = account["account"].account_id
    BlockCodeService(session).apply(account_id=acc, alias="ACCOUNT_DELINQUENT_B30",
                                    reason="dpd", actor="system",
                                    event="DELINQUENCY")
    with pytest.raises(CoreConflict) as exc:
        AuthorisationService(session).authorise(account_id=acc, amount_paise=100_000)
    assert exc.value.code == "AUTHORISATION_BLOCKED"


def test_card_level_block_requires_a_card(account, session):
    with pytest.raises(Conflict) as exc:
        BlockCodeService(session).apply(
            account_id=account["account"].account_id, alias="CARD_TEMP_BLOCK",
            reason="missing card", actor="ops.one")
    assert exc.value.code == "CARD_ID_REQUIRED"
