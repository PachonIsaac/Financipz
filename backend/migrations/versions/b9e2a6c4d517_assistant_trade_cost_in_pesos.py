"""the assistant's view of the trades also gives the cost of each one, in USDT and in pesos

Revision ID: b9e2a6c4d517
Revises: a7c3e5f19b24
Create Date: 2026-12-09 17:00:00

Asked how much was invested in crypto in pesos, the model joined the trades to the exchange rates by the exact
day. The rates start on a later day than the first trades, so those trades were dropped without a word and the
total came out short. The view now carries the numbers: `total_usdt` (quantity times price on a USDT pair),
`trm` (the rate of the trade's day, or of the closest earlier day within a week) and `total_cop`. Where there is
no rate they are null, so a missing rate can be seen and counted instead of vanishing from a join.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "b9e2a6c4d517"
down_revision: Union[str, Sequence[str], None] = "a7c3e5f19b24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_VIEW = """
CREATE OR REPLACE VIEW llm.crypto_trades AS
SELECT
    (t.executed_at AT TIME ZONE 'America/Bogota')::date AS day,
    a.name AS account,
    t.pair,
    t.side,
    t.quantity,
    t.price,
    t.fee,
    t.fee_asset,
    CASE WHEN t.pair LIKE '%USDT' THEN t.quantity * t.price END AS total_usdt,
    rate.value AS trm,
    CASE WHEN t.pair LIKE '%USDT' THEN t.quantity * t.price * rate.value END AS total_cop
FROM public.crypto_trades t
JOIN public.accounts a ON a.id = t.account_id
LEFT JOIN LATERAL (
    SELECT f.value
    FROM public.fx_rates f
    WHERE f.currency = 'USD'
      AND f.date <= (t.executed_at AT TIME ZONE 'America/Bogota')::date
      AND f.date >= (t.executed_at AT TIME ZONE 'America/Bogota')::date - 7
    ORDER BY f.date DESC
    LIMIT 1
) rate ON true
"""

OLD_VIEW = """
CREATE OR REPLACE VIEW llm.crypto_trades AS
SELECT (t.executed_at AT TIME ZONE 'America/Bogota')::date AS day, a.name AS account,
       t.pair, t.side, t.quantity, t.price, t.fee, t.fee_asset
FROM public.crypto_trades t
JOIN public.accounts a ON a.id = t.account_id
"""


def upgrade() -> None:
    op.execute(NEW_VIEW)


def downgrade() -> None:
    # A view cannot lose columns with CREATE OR REPLACE.
    op.execute("DROP VIEW llm.crypto_trades")
    op.execute(OLD_VIEW)
    op.execute("GRANT SELECT ON llm.crypto_trades TO financipz_llm")
