"""The snapshot of the assistant reads the `llm` views; the application reads the tables. Both must say the same."""

from contextlib import contextmanager
from datetime import datetime, time, timedelta
from decimal import Decimal

from app.domain.entities import LOCAL_TIMEZONE
from app.domain.periods import add_months, local_today, month_start
from app.services import assistant_snapshot
from tests.api.helpers import API, add_rate, create_account, create_category, create_transaction


class SameTransaction:
    """An engine that sees the data of the test, which is never committed. A savepoint undoes what a query sets."""

    def __init__(self, connection):
        self.connection = connection

    @contextmanager
    def connect(self):
        savepoint = self.connection.begin_nested()

        class Connected:
            execute = self.connection.execute
            rollback = savepoint.rollback

        yield Connected


def test_the_figures_are_the_ones_the_application_shows(client, db, connection):
    today = local_today()
    month = month_start(today)

    def at(day):
        return datetime.combine(day, time(0, 30), tzinfo=LOCAL_TIMEZONE).isoformat()

    add_rate(db, month - timedelta(days=200), "3900")
    add_rate(db, month - timedelta(days=1), "4000.55")
    bank = create_account(client, "Banco", initial=9_000_000)
    dollars = create_account(client, "Dólares", "savings", "USD", initial=500)
    card = create_account(client, "Visa", "credit_card")
    exchange = create_account(client, "Binance", "exchange", "USD", initial=70)
    food = create_category(client, "Restaurantes")
    salary = create_category(client, "Salario", "income")
    for first in (add_months(month, -1), month):
        create_transaction(client, bank, "income", 5_000_000, date=at(first), category_id=salary["id"])
        create_transaction(client, card, "expense", 850_000, date=at(first), category_id=food["id"], merchant="RAPPI")
        create_transaction(client, bank, "expense", "99999.50", date=at(first))
        create_transaction(client, bank, "transfer", 300_000, date=at(first), target_account_id=card["id"],
                           classification="payment")  # fmt: skip
        create_transaction(client, bank, "transfer", 120_000, date=at(first), classification="expense")
        create_transaction(client, exchange, "expense", 5, date=at(first))
    create_transaction(client, dollars, "expense", "19.99", date=at(month), category_id=food["id"])
    viaje = {"account_id": bank["id"], "name": "Viaje", "target_amount": "3000000"}
    envelope = client.post(f"{API}/envelopes", json=viaje)
    client.post(f"{API}/envelopes/{envelope.json()['id']}/entries", json={"kind": "contribute", "amount": "1000000"})

    data = assistant_snapshot.load(SameTransaction(connection), today)
    figures = assistant_snapshot.Figures(data)

    summary = client.get(f"{API}/summary", params={"month": month.strftime("%Y-%m")}).json()
    assert figures.income == Decimal(summary["income"])
    assert figures.expenses == Decimal(summary["expenses"])
    shown = {item["name"]: Decimal(item["amount"]) for item in summary["expenses_by_category"]}
    assert {item.name: item.spent for item in figures.categories} == shown
    previous = summary["trend"][-2]
    assert figures.monthly_expenses == Decimal(previous["expenses"])
    assert figures.monthly_net == Decimal(previous["balance"])

    wealth = client.get(f"{API}/wealth").json()
    assert abs(figures.available - Decimal(wealth["available"])) < 1
    assert figures.debt == Decimal(wealth["credit_card_debt"])
    assert figures.reserved == 1_000_000
    assert "Visa" in assistant_snapshot.render(data)
