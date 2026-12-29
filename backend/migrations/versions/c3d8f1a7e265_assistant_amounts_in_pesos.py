"""the assistant's views give the amounts in pesos and the currency of everything

Revision ID: c3d8f1a7e265
Revises: b9e2a6c4d517
Create Date: 2026-12-29 11:30:00

To answer in pesos, the model joined the movements to the exchange rates by the exact day (weekends and holidays have
none) or multiplied by the rate of a transfer (only transfers between currencies have it). Either way dollars were
lost, or added up as pesos, without a word. As with the crypto trades, the views now carry the numbers:

* transactions: `trm` (the rate of the movement's day, or of the closest earlier day within a week) and `amount_cop`
  (the amount itself when it is in pesos). Where a dollar amount has no rate, `amount_cop` is null, so it can be
  counted. `target_currency` says the currency of `target_amount`.
* accounts: `balance_cop`, with the latest rate up to today: a balance is worth what it is worth now, as in the
  application, which does not limit how old that rate may be.
* envelopes and envelope_entries: `currency`, the one of the account that holds the money.

Columns are only added, at the end, so what reads the views today keeps working.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "c3d8f1a7e265"
down_revision: Union[str, Sequence[str], None] = "b9e2a6c4d517"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLE = "financipz_llm"
API_ROLES = ("anon", "authenticated", "service_role")

BALANCE = """a.initial_balance
      + COALESCE((
            SELECT SUM(CASE WHEN t.type IN ('income', 'adjustment_in') THEN t.amount ELSE -t.amount END)
            FROM public.transactions t WHERE t.account_id = a.id AND t.status = 'confirmed'
        ), 0)
      + COALESCE((
            SELECT SUM(COALESCE(t.target_amount, t.amount))
            FROM public.transactions t
            WHERE t.target_account_id = a.id AND t.type = 'transfer' AND t.status = 'confirmed'
        ), 0)"""

NEW_ACCOUNTS = f"""
CREATE OR REPLACE VIEW llm.accounts AS
SELECT
    held.name,
    held.type,
    held.currency,
    held.counterparty,
    held.archived,
    held.include_in_balance,
    held.balance,
    CASE held.currency
        WHEN 'COP' THEN held.balance
        WHEN 'USD' THEN ROUND(held.balance * (
            SELECT f.value
            FROM public.fx_rates f
            WHERE f.currency = 'USD' AND f.date <= (now() AT TIME ZONE 'America/Bogota')::date
            ORDER BY f.date DESC
            LIMIT 1
        ), 2)
    END AS balance_cop
FROM (
    SELECT
        a.name,
        a.type,
        a.currency,
        a.counterparty,
        a.archived,
        a.include_in_balance,
        {BALANCE} AS balance
    FROM public.accounts a
) held
"""

OLD_ACCOUNTS = f"""
CREATE VIEW llm.accounts AS
SELECT
    a.name,
    a.type,
    a.currency,
    a.counterparty,
    a.archived,
    a.include_in_balance,
    {BALANCE} AS balance
FROM public.accounts a
"""

TRANSACTION_COLUMNS = """
    (t.date AT TIME ZONE 'America/Bogota')::date AS day,
    t.type,
    t.amount,
    t.currency,
    a.name AS account,
    ta.name AS target_account,
    c.name AS category,
    pc.name AS parent_category,
    t.merchant,
    t.note,
    t.classification,
    t.target_amount,
    t.fx_rate,
    t.source"""

TRANSACTION_TABLES = """
FROM public.transactions t
LEFT JOIN public.accounts a ON a.id = t.account_id
LEFT JOIN public.accounts ta ON ta.id = t.target_account_id
LEFT JOIN public.categories c ON c.id = t.category_id
LEFT JOIN public.categories pc ON pc.id = c.parent_id"""

NEW_TRANSACTIONS = f"""
CREATE OR REPLACE VIEW llm.transactions AS
SELECT {TRANSACTION_COLUMNS},
    rate.value AS trm,
    CASE t.currency
        WHEN 'COP' THEN t.amount
        WHEN 'USD' THEN ROUND(t.amount * rate.value, 2)
    END AS amount_cop,
    ta.currency AS target_currency
{TRANSACTION_TABLES}
LEFT JOIN LATERAL (
    SELECT f.value
    FROM public.fx_rates f
    WHERE f.currency = 'USD'
      AND f.date <= (t.date AT TIME ZONE 'America/Bogota')::date
      AND f.date >= (t.date AT TIME ZONE 'America/Bogota')::date - 7
    ORDER BY f.date DESC
    LIMIT 1
) rate ON true
WHERE t.status = 'confirmed'
"""

OLD_TRANSACTIONS = f"""
CREATE VIEW llm.transactions AS
SELECT {TRANSACTION_COLUMNS}
{TRANSACTION_TABLES}
WHERE t.status = 'confirmed'
"""

ENVELOPES = """
{create} llm.envelopes AS
SELECT
    e.name,
    a.name AS account,
    e.target_amount,
    e.due_date,
    e.repeats_yearly,
    e.archived,
    COALESCE((SELECT SUM(x.amount) FROM public.envelope_entries x WHERE x.envelope_id = e.id), 0) AS held{currency}
FROM public.envelopes e
JOIN public.accounts a ON a.id = e.account_id
"""

NEW_ENTRIES = """
CREATE OR REPLACE VIEW llm.envelope_entries AS
SELECT e.name AS envelope, x.amount, x.date AS day, x.note, a.currency
FROM public.envelope_entries x
JOIN public.envelopes e ON e.id = x.envelope_id
JOIN public.accounts a ON a.id = e.account_id
"""

OLD_ENTRIES = """
CREATE VIEW llm.envelope_entries AS
SELECT e.name AS envelope, x.amount, x.date AS day, x.note
FROM public.envelope_entries x
JOIN public.envelopes e ON e.id = x.envelope_id
"""

NEW_VIEWS = (
    NEW_ACCOUNTS,
    NEW_TRANSACTIONS,
    ENVELOPES.format(create="CREATE OR REPLACE VIEW", currency=",\n    a.currency"),
    NEW_ENTRIES,
)
OLD_VIEWS = {
    "accounts": OLD_ACCOUNTS,
    "transactions": OLD_TRANSACTIONS,
    "envelopes": ENVELOPES.format(create="CREATE VIEW", currency=""),
    "envelope_entries": OLD_ENTRIES,
}


def upgrade() -> None:
    # Replacing a view keeps its owner and its grants.
    for statement in NEW_VIEWS:
        op.execute(statement)


def downgrade() -> None:
    # A view cannot lose columns with CREATE OR REPLACE. The new ones get the same grants as the first ones had.
    for name, statement in OLD_VIEWS.items():
        op.execute(f"DROP VIEW llm.{name}")
        op.execute(statement)
        op.execute(f"REVOKE ALL ON llm.{name} FROM PUBLIC")
        op.execute(
            f"""
            DO $$
            DECLARE role_name text;
            BEGIN
                FOREACH role_name IN ARRAY ARRAY[{", ".join(repr(role) for role in API_ROLES)}] LOOP
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                        EXECUTE format('REVOKE ALL ON llm.{name} FROM %I', role_name);
                    END IF;
                END LOOP;
            END $$;
            """
        )
        op.execute(f"GRANT SELECT ON llm.{name} TO {ROLE}")
