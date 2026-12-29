"""read-only views for the assistant

Revision ID: a7c3e5f19b24
Revises: a5e8d3b7c142
Create Date: 2026-12-09 15:00:00

The assistant answers questions about the finances with a language model. What it may read is decided here,
by the database, not by the model or by the application:

* A schema `llm` holds views of the data worth asking about. They are owned by the table owner, so they read
  through row level security; nothing else is granted.
* The role `financipz_llm` can use that schema and select from those views, and nothing in `public`. In
  particular it cannot see the stored credentials, the ingest token, the processed emails or the card digits.
  It is created without a password and cannot log in until one is set out of band (see `app.jobs.setup_llm_role`).
* The views apply the business rules, so a model cannot get them wrong: only confirmed movements count, the
  dates are Colombian days, and names replace identifiers.
* The role is read-only and has a short statement timeout whatever the application does.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "a7c3e5f19b24"
down_revision: Union[str, Sequence[str], None] = "a5e8d3b7c142"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ROLE = "financipz_llm"
API_ROLES = ("anon", "authenticated", "service_role")
VIEWS = (
    "accounts",
    "categories",
    "transactions",
    "budgets",
    "envelopes",
    "envelope_entries",
    "fx_rates",
    "crypto_balances",
    "crypto_trades",
)

ACCOUNTS = """
CREATE VIEW llm.accounts AS
SELECT
    a.name,
    a.type,
    a.currency,
    a.counterparty,
    a.archived,
    a.include_in_balance,
    a.initial_balance
      + COALESCE((
            SELECT SUM(CASE WHEN t.type IN ('income', 'adjustment_in') THEN t.amount ELSE -t.amount END)
            FROM public.transactions t WHERE t.account_id = a.id AND t.status = 'confirmed'
        ), 0)
      + COALESCE((
            SELECT SUM(COALESCE(t.target_amount, t.amount))
            FROM public.transactions t
            WHERE t.target_account_id = a.id AND t.type = 'transfer' AND t.status = 'confirmed'
        ), 0) AS balance
FROM public.accounts a
"""

CATEGORIES = """
CREATE VIEW llm.categories AS
SELECT c.name, p.name AS parent, c.type
FROM public.categories c
LEFT JOIN public.categories p ON p.id = c.parent_id
"""

TRANSACTIONS = """
CREATE VIEW llm.transactions AS
SELECT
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
    t.source
FROM public.transactions t
LEFT JOIN public.accounts a ON a.id = t.account_id
LEFT JOIN public.accounts ta ON ta.id = t.target_account_id
LEFT JOIN public.categories c ON c.id = t.category_id
LEFT JOIN public.categories pc ON pc.id = c.parent_id
WHERE t.status = 'confirmed'
"""

BUDGETS = """
CREATE VIEW llm.budgets AS
SELECT c.name AS category, b.month, b.limit_amount
FROM public.budgets b
JOIN public.categories c ON c.id = b.category_id
"""

ENVELOPES = """
CREATE VIEW llm.envelopes AS
SELECT
    e.name,
    a.name AS account,
    e.target_amount,
    e.due_date,
    e.repeats_yearly,
    e.archived,
    COALESCE((SELECT SUM(x.amount) FROM public.envelope_entries x WHERE x.envelope_id = e.id), 0) AS held
FROM public.envelopes e
JOIN public.accounts a ON a.id = e.account_id
"""

ENVELOPE_ENTRIES = """
CREATE VIEW llm.envelope_entries AS
SELECT e.name AS envelope, x.amount, x.date AS day, x.note
FROM public.envelope_entries x
JOIN public.envelopes e ON e.id = x.envelope_id
"""

FX_RATES = "CREATE VIEW llm.fx_rates AS SELECT date AS day, currency, value, source FROM public.fx_rates"

CRYPTO_BALANCES = """
CREATE VIEW llm.crypto_balances AS
SELECT b.date AS day, a.name AS account, b.asset, b.quantity, b.value_usd
FROM public.crypto_balances b
JOIN public.accounts a ON a.id = b.account_id
"""

CRYPTO_TRADES = """
CREATE VIEW llm.crypto_trades AS
SELECT (t.executed_at AT TIME ZONE 'America/Bogota')::date AS day, a.name AS account,
       t.pair, t.side, t.quantity, t.price, t.fee, t.fee_asset
FROM public.crypto_trades t
JOIN public.accounts a ON a.id = t.account_id
"""


def upgrade() -> None:
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}') THEN
                CREATE ROLE {ROLE} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
            END IF;
        END $$;
        """
    )
    op.execute(f"ALTER ROLE {ROLE} SET default_transaction_read_only = on")
    op.execute(f"ALTER ROLE {ROLE} SET statement_timeout = '8s'")
    op.execute(f"ALTER ROLE {ROLE} SET idle_in_transaction_session_timeout = '15s'")

    op.execute("CREATE SCHEMA llm")
    for statement in (ACCOUNTS, CATEGORIES, TRANSACTIONS, BUDGETS, ENVELOPES, ENVELOPE_ENTRIES, FX_RATES, CRYPTO_BALANCES, CRYPTO_TRADES):
        op.execute(statement)

    # Nobody but the owner and the assistant's role: not the public pseudo-role, not the REST layer's roles.
    op.execute("REVOKE ALL ON SCHEMA llm FROM PUBLIC")
    op.execute("REVOKE ALL ON ALL TABLES IN SCHEMA llm FROM PUBLIC")
    op.execute(
        f"""
        DO $$
        DECLARE role_name text;
        BEGIN
            FOREACH role_name IN ARRAY ARRAY[{", ".join(repr(role) for role in API_ROLES)}] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                    EXECUTE format('REVOKE ALL ON SCHEMA llm FROM %I', role_name);
                    EXECUTE format('REVOKE ALL ON ALL TABLES IN SCHEMA llm FROM %I', role_name);
                END IF;
            END LOOP;
        END $$;
        """
    )
    op.execute(f"GRANT USAGE ON SCHEMA llm TO {ROLE}")
    op.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA llm TO {ROLE}")
    # The role has no search path to `public`'s objects it could use, and nothing there is granted to it.
    op.execute(f"ALTER ROLE {ROLE} SET search_path = llm")


def downgrade() -> None:
    op.execute("DROP SCHEMA IF EXISTS llm CASCADE")
    op.execute(f"ALTER ROLE {ROLE} RESET ALL")
    # The role is left in place (it owns nothing and can do nothing); drop it by hand if it is not wanted.
