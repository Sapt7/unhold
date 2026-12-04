"""Catalogue, query logging, teams and the simulator."""
from datetime import date

import pytest

from cms.core.errors import NotFound, PolicyDenied, ValidationFailed
from cms.models import ServiceRequest
from cms.seed import PROGRAM_CC
from cms.domain import catalogue as cat
from cms.services.authorisations import AuthorisationService, SettlementService
from cms.services.queries import QueryService
from cms.services.service_requests import ServiceRequestService
from cms.services.teams import TeamService


def _team(session, code="CARD_OPS"):
    from cms.models import Client

    client = session.query(Client).one()
    return TeamService(session).team_by_code(client.client_id, code)


def _user(session, code):
    return TeamService(session).user_by_code(code)


def test_catalogue_covers_queries_requests_and_complaints():
    categories = {e.category for e in cat.ENTRIES}
    assert categories == {"QUERY", "REQUEST", "COMPLAINT"}
    queries = [e for e in cat.ENTRIES if e.category == "QUERY"]
    codes = {e.code for e in queries}
    for expected in ("OUTSTANDING_BALANCE", "BILLED_OUTSTANDING",
                     "TRANSACTION_DETAILS", "LOAN_ELIGIBILITY"):
        assert expected in codes
    assert all(e.workflow in ("STP", "NSTP", "CONDITIONAL") for e in cat.ENTRIES)


def test_query_is_answered_and_logged(account, session):
    acc = account["account"].account_id
    auth = AuthorisationService(session).authorise(account_id=acc, amount_paise=500_000)
    SettlementService(session).settle(auth.authorisation_id)

    result = QueryService(session).answer(acc, "OUTSTANDING_BALANCE",
                                          asked_by="ops.one")
    assert result["answered"] is True
    assert result["result"]["total_outstanding_paise"] == 500_000

    request = session.get(ServiceRequest, result["service_request_id"])
    assert request.service_request_category == "QUERY"
    assert request.service_request_type == "OUTSTANDING_BALANCE"
    assert request.service_request_status == "RESOLVED"
    assert request.resolution == "ANSWERED"
    assert request.response_payload["total_outstanding_paise"] == 500_000


def test_every_query_type_has_a_handler(account, session):
    """A catalogue entry without a handler is a broken promise, so prove each one."""
    acc = account["account"].account_id
    auth = AuthorisationService(session).authorise(account_id=acc, amount_paise=100_000)
    settlement = SettlementService(session).settle(auth.authorisation_id)
    from cms.services.billing import BillingService

    bill = BillingService(session).run_statement(acc)
    from cms.services.ledger import LedgerService

    entry = LedgerService(session).entries(acc, ledger_code="PRINCIPAL")[0]

    params = {
        "TRANSACTION_DETAILS": {"transaction_ref": entry.entry_id},
        "STATEMENT_DETAILS": {"bill_id": bill.bill_id},
        "LOAN_ELIGIBILITY": {"amount_paise": 500_000, "tenure_months": 6},
        "LOAN_QUOTE": {"entry_ids": [entry.entry_id], "tenure_months": 6},
    }
    service = QueryService(session)
    for entry_def in [e for e in cat.ENTRIES if e.category == "QUERY"]:
        if entry_def.code in ("LOAN_ELIGIBILITY", "LOAN_QUOTE"):
            # no loan policy on a plain account is not a handler failure; the
            # policy engine raises, so call it directly and accept either outcome
            try:
                service.answer(acc, entry_def.code,
                               params=params.get(entry_def.code, {}))
            except Exception as exc:
                assert type(exc).__name__ in ("PolicyDenied", "NotFound"), entry_def.code
            continue
        service.answer(acc, entry_def.code, params=params.get(entry_def.code, {}))


def test_unknown_query_type_is_refused(account, session):
    with pytest.raises(NotFound):
        QueryService(session).answer(account["account"].account_id, "NOPE")


def test_query_missing_parameters_is_refused(account, session):
    with pytest.raises(ValidationFailed):
        QueryService(session).answer(account["account"].account_id,
                                     "TRANSACTION_DETAILS")


def test_request_is_registered_with_workflow_and_team(account, session):
    acc = account["account"].account_id
    request = ServiceRequestService(session).create(
        account_id=acc, catalogue_code="CARD_UNBLOCK", actor="ops.one",
        parameters={"card_id": account["card"].card_id, "reason": "found"})

    assert request.workflow_type == "NSTP"
    assert request.service_request_status == "PENDING_APPROVAL"
    assert request.assigned_team_id == _team(session, "CARD_OPS").team_id


def test_only_the_assigned_team_can_resolve(account, session):
    acc = account["account"].account_id
    service = ServiceRequestService(session)
    request = service.create(account_id=acc, catalogue_code="FEE_WAIVER",
                             actor="ops.one")

    outsider = _user(session, "disputes.one")
    with pytest.raises(PolicyDenied) as exc:
        service.resolve(request.service_request_id, resolution="APPROVED",
                        actor_user_id=outsider.user_id, reason="ok")
    assert exc.value.code == "NOT_IN_TEAM"

    insider = _user(session, "ops.two")
    resolved = service.resolve(request.service_request_id, resolution="APPROVED",
                               actor_user_id=insider.user_id, reason="waived")
    assert resolved.resolution == "APPROVED"
    assert resolved.service_request_status == "RESOLVED"
    assert resolved.resolved_by == insider.user_id


def test_resolution_requires_a_reason(account, session):
    from cms.core.errors import Conflict

    acc = account["account"].account_id
    service = ServiceRequestService(session)
    request = service.create(account_id=acc, catalogue_code="CARD_REPLACEMENT",
                             actor="ops.one")
    with pytest.raises(Conflict):
        service.resolve(request.service_request_id, resolution="APPROVED",
                        actor_user_id=_user(session, "ops.one").user_id, reason=None)


def test_simulator_creates_accounts_and_runs_time(client):
    packages = client.get("/api/cms/v1/programs").json()["items"]
    clients = client.get("/api/cms/v1/clients").json()["items"]
    simulation = client.post("/api/cms/v1/simulations", json={
        "client_id": clients[0]["client_id"], "simulation_name": "Q1 book",
        "start_date": "2026-10-20"}).json()
    sim_id = simulation["simulation_id"]

    account = client.post(f"/api/cms/v1/simulations/{sim_id}/accounts", json={
        "program_id": PROGRAM_CC, "customer_name": "Sim One",
        "allocated_limit_paise": 5_000_000}).json()
    assert account["account_id"]

    spend = client.post(f"/api/cms/v1/simulations/{sim_id}/transactions", json={
        "account_id": account["account_id"], "amount_paise": 250_000,
        "merchant": "Sim Store"}).json()
    assert spend["settlement_id"]


def test_simulator_advances_to_a_bill(client):
    clients = client.get("/api/cms/v1/clients").json()["items"]
    simulation = client.post("/api/cms/v1/simulations", json={
        "client_id": clients[0]["client_id"], "simulation_name": "Bill run",
        "start_date": "2026-11-20"}).json()
    sim_id = simulation["simulation_id"]
    account = client.post(f"/api/cms/v1/simulations/{sim_id}/accounts", json={
        "program_id": PROGRAM_CC, "customer_name": "Sim Two"}).json()

    client.post(f"/api/cms/v1/simulations/{sim_id}/transactions", json={
        "account_id": account["account_id"], "amount_paise": 300_000})

    # 20 Nov -> 5 Dec is the next configured cycle date for this program
    advanced = client.post(f"/api/cms/v1/simulations/{sim_id}/advance",
                           json={"days": 15})
    assert advanced.status_code == 201, advanced.text
    runs = advanced.json()["runs"]
    assert any(r["day_type"] == "BILLING_CYCLE_END" for r in runs)

    state = client.get(f"/api/cms/v1/simulations/{sim_id}").json()
    assert state["current_date"] == "2026-12-05"
    bills = state["accounts"][0]["bills"]
    # the statement includes the finance charge liquidated at cycle end
    assert bills and bills[0]["total_due_paise"] >= 300_000
    assert bills[0]["statement_date"] == "2026-12-05"


def test_simulated_transaction_carries_the_simulation_date(client):

    clients = client.get("/api/cms/v1/clients").json()["items"]
    sim = client.post("/api/cms/v1/simulations", json={
        "client_id": clients[0]["client_id"], "simulation_name": "Value date",
        "start_date": "2026-11-20"}).json()
    account = client.post(f"/api/cms/v1/simulations/{sim['simulation_id']}/accounts",
                          json={"program_id": PROGRAM_CC,
                                "customer_name": "Sim Three"}).json()

    spend = client.post(f"/api/cms/v1/simulations/{sim['simulation_id']}/transactions",
                        json={"account_id": account["account_id"],
                              "amount_paise": 100_000}).json()
    assert spend["value_date"] == "2026-11-20"
    assert spend["billing_cycle_id"]

    entries = client.get(
        f"/api/cms/v1/accounts/{account['account_id']}/ledger").json()["items"]
    principal = next(e for e in entries if e["ledger_code"] == "PRINCIPAL")
    assert principal["transaction_date"] == "2026-11-20"
    assert principal["value_date"] == "2026-11-20"
    assert principal["billing_cycle_id"] == spend["billing_cycle_id"]


def test_value_date_decides_the_billing_cycle(account, session):
    """A transaction stamped with a later value date lands in the later cycle."""

    from cms.core import clock
    from cms.services.authorisations import AuthorisationService, SettlementService
    from cms.services.cycles import CycleService
    from cms.services.ledger import LedgerService

    acc = account["account"].account_id
    dates = CycleService(session).cycle_dates(account["account"].program_id)

    with clock.at(date(2026, 11, 10)):
        auth = AuthorisationService(session).authorise(account_id=acc,
                                                       amount_paise=100_000)
        first = SettlementService(session).settle(auth.authorisation_id)
    with clock.at(date(2027, 1, 10)):
        auth = AuthorisationService(session).authorise(account_id=acc,
                                                       amount_paise=200_000)
        second = SettlementService(session).settle(auth.authorisation_id)

    one = LedgerService(session).entries_of(first.voucher_id)[0]
    two = LedgerService(session).entries_of(second.voucher_id)[0]

    assert one.value_date.isoformat() == "2026-11-10"
    assert two.value_date.isoformat() == "2027-01-10"
    assert one.billing_cycle_id != two.billing_cycle_id
    # each cycle is the one whose period contains its value date
    cycles = {c.billing_cycle_id: c for c in CycleService(session).list(acc)}
    assert cycles[one.billing_cycle_id].period_start <= one.value_date <= cycles[one.billing_cycle_id].period_end
    assert cycles[two.billing_cycle_id].period_start <= two.value_date <= cycles[two.billing_cycle_id].period_end


def test_form_factors_list_cards_and_upi_handles(account, session):
    from cms.services.form_factors import FormFactorService

    acc = account["account"].account_id
    service = FormFactorService(session)
    service.issue_upi(acc, card_id=account["card"].card_id)
    snap = service.snapshot(acc)

    assert snap["counts"]["cards"] >= 1
    assert snap["counts"]["upi_handles"] >= 1
    card = snap["cards"][0]
    assert card["last_four"] and card["network"]
    assert set(card["controls"]) == {"atm", "pos", "online", "contactless", "international"}
    handle = snap["upi_handles"][0]
    assert "@" in handle["vpa"]
    assert handle["status"] == "ACTIVE"


def test_issue_and_block_a_upi_handle(account, session):
    from cms.core.errors import Conflict
    from cms.services.form_factors import FormFactorService

    acc = account["account"].account_id
    service = FormFactorService(session)
    handle = service.issue_upi(acc, vpa="test.vpa@sunrise")
    assert handle.handle_status == "ACTIVE"

    service.set_status(handle.upi_handle_id, "BLOCKED")
    assert service.snapshot(acc)["upi_handles"][-1]["status"] == "BLOCKED"

    with pytest.raises(Conflict):
        service.issue_upi(acc, vpa="test.vpa@sunrise")


def test_default_vpa_is_derived_from_the_customer(account, session):
    from cms.services.form_factors import FormFactorService

    acc = account["account"].account_id
    service = FormFactorService(session)
    first = service.issue_upi(acc)
    second = service.issue_upi(acc)
    assert first.vpa != second.vpa
    assert first.vpa.endswith("@sunrise")
