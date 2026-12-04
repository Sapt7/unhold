"""Numeric identifiers."""
from sqlalchemy import select

from cms.models import Account, Bill, Customer, LedgerEntry


def test_every_record_gets_a_number(account, session):
    customer = session.get(Customer, account["customer"].customer_id)
    acc = session.get(Account, account["account"].account_id)
    assert customer.customer_number and acc.account_number
    assert customer.customer_number != acc.account_number


def test_numbers_are_globally_unique(account, session):
    numbers = [row for row in session.scalars(
        select(Bill.bill_reference)) if row is not None]
    numbers += [row for row in session.scalars(
        select(LedgerEntry.transaction_number)) if row is not None]
    assert len(numbers) == len(set(numbers))


def test_search_finds_a_record_by_number(client):
    from cms.tests.test_api import _authorise_and_settle, _setup

    ids = _setup(client, mobile="9876500777")
    acc = ids["account"]
    _authorise_and_settle(client, acc, 100_000)
    client.post(f"/api/cms/v1/accounts/{acc}/bills/run", json={})
    bill = client.get(f"/api/cms/v1/accounts/{acc}/bills").json()["items"][0]
    entries = client.get(f"/api/cms/v1/accounts/{acc}/ledger").json()["items"]

    bill_number = bill["number"]
    entry = entries[0]
    txn_number = entry["number"]
    assert bill_number and txn_number

    found = client.get(f"/api/cms/v1/search?q={bill_number}").json()
    assert found["match"]["kind"] == "bill"
    assert found["match"]["record_id"] == bill["bill_id"]

    found = client.get(f"/api/cms/v1/search?q={txn_number}").json()
    assert found["match"]["kind"] == "transaction"
    assert found["match"]["record_id"] == entry["entry_id"]


def test_search_by_text_is_not_a_number(client):
    result = client.get("/api/cms/v1/search?q=Ishita").json()
    assert result["match"] is None
    assert "numeric" in result["reason"]


def test_search_reports_an_unknown_number(client):
    result = client.get("/api/cms/v1/search?q=99999999").json()
    assert result["match"] is None
    assert "no record" in result["reason"]


def test_urls_accept_the_numeric_alias(client):
    from cms.tests.test_api import _authorise_and_settle, _setup

    ids = _setup(client, mobile="9876500888")
    acc = ids["account"]
    _authorise_and_settle(client, acc, 250_000)
    client.post(f"/api/cms/v1/accounts/{acc}/bills/run", json={})

    account = client.get(f"/api/cms/v1/accounts/{acc}").json()
    number = account["number"]
    bill = client.get(f"/api/cms/v1/accounts/{acc}/bills").json()["items"][0]

    # the canonical key and the alias address the same record
    by_alias = client.get(f"/api/cms/v1/accounts/{number}")
    assert by_alias.status_code == 200
    assert by_alias.json()["account_id"] == acc

    by_alias = client.get(f"/api/cms/v1/bills/{bill['number']}")
    assert by_alias.status_code == 200
    assert by_alias.json()["bill_id"] == bill["bill_id"]

    lines = client.get(f"/api/cms/v1/bills/{bill['number']}/lines")
    assert lines.status_code == 200

    # a nested alias resolves too: account number, then bill subresource
    nested = client.get(f"/api/cms/v1/accounts/{number}/bills")
    assert nested.status_code == 200
    assert nested.json()["items"][0]["bill_id"] == bill["bill_id"]


def test_unknown_alias_is_a_404(client):
    assert client.get("/api/cms/v1/bills/99999999").status_code == 404
    assert client.get("/api/cms/v1/accounts/99999999").status_code == 404


def test_alias_works_on_loans_and_schedules(client):
    from cms.tests.test_api import _authorise_and_settle, _setup

    ids = _setup(client, mobile="9876500999")
    acc = ids["account"]
    _authorise_and_settle(client, acc, 900_000)
    entries = client.get(f"/api/cms/v1/accounts/{acc}/ledger").json()["items"]
    purchase = next(e for e in entries if e["ledger_code"] == "PRINCIPAL"
                    and e["due_amount_paise"] > 0)
    quote = client.post(f"/api/cms/v1/accounts/{acc}/loans/quotes", json={
        "entry_ids": [purchase["entry_id"]], "tenure_months": 6}).json()
    convert = client.post(f"/api/cms/v1/accounts/{acc}/loans", json={
        "quote_id": quote["quote_id"], "consent_ref": "C1"})
    assert convert.status_code == 201, convert.text

    loans = client.get(f"/api/cms/v1/accounts/{acc}/loans").json()["items"]
    loan = loans[0]
    by_alias = client.get(f"/api/cms/v1/loans/{loan['number']}")
    assert by_alias.status_code == 200
    assert by_alias.json()["loan_id"] == loan["loan_id"]

    schedule = client.get(f"/api/cms/v1/loans/{loan['number']}/schedule")
    assert schedule.status_code == 200
    assert len(schedule.json()["items"]) == 6
