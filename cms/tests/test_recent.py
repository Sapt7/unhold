"""Recently viewed accounts and the customer directory."""
from cms.tests.test_api import _setup

ACTOR = {"X-Actor": "tester.one"}


def test_opening_an_account_records_it(client):
    ids = _setup(client, mobile="9876500111")
    client.get(f"/api/crm/v1/accounts/{ids['account']}/context", headers=ACTOR)

    recent = client.get("/api/crm/v1/recent-accounts", headers=ACTOR).json()
    assert recent["count"] == 1
    assert recent["items"][0]["account_id"] == ids["account"]
    assert recent["items"][0]["customer_name"] == "API Tester"


def test_reopening_does_not_duplicate(client):
    ids = _setup(client, mobile="9876500222")
    for _ in range(3):
        client.get(f"/api/crm/v1/accounts/{ids['account']}/context", headers=ACTOR)
    recent = client.get("/api/crm/v1/recent-accounts", headers=ACTOR).json()
    accounts = [r["account_id"] for r in recent["items"]]
    assert accounts.count(ids["account"]) == 1


def test_recent_list_is_capped_at_twenty(client):
    from cms.services.recent import KEEP

    first = _setup(client, mobile="9876500333")
    client.get(f"/api/crm/v1/accounts/{first['account']}/context",
               headers={"X-Actor": "cap.tester"})
    for index in range(KEEP + 3):
        ids = _setup(client, mobile=f"98765{index:05d}")
        client.get(f"/api/crm/v1/accounts/{ids['account']}/context",
                   headers={"X-Actor": "cap.tester"})

    recent = client.get("/api/crm/v1/recent-accounts?limit=50",
                        headers={"X-Actor": "cap.tester"}).json()
    assert recent["count"] == KEEP
    assert KEEP == 20


def test_recent_is_per_actor(client):
    ids = _setup(client, mobile="9876500444")
    client.get(f"/api/crm/v1/accounts/{ids['account']}/context",
               headers={"X-Actor": "alice"})
    assert client.get("/api/crm/v1/recent-accounts",
                      headers={"X-Actor": "bob"}).json()["count"] == 0


def test_customer_directory_lists_details_and_accounts(client):
    ids = _setup(client, mobile="9876500555")
    directory = client.get("/api/crm/v1/customers").json()
    row = next(c for c in directory["items"] if c["customer_id"] == ids["customer"])
    assert row["cif"] and row["name"] and row["mobile"]
    assert row["program_id"]
    assert row["accounts"][0]["account_id"] == ids["account"]


def test_customer_directory_can_be_searched(client):
    _setup(client, mobile="9876500666")
    found = client.get("/api/crm/v1/customers?q=9876500666").json()
    assert found["count"] == 1
    assert found["items"][0]["mobile"] == "9876500666"
