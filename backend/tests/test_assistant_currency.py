"""The checks of `assistant_currency`, one statement at a time. Nothing here reads a database."""

import importlib.util
import time
from pathlib import Path

import pytest
import sqlglot

from app.services import assistant_currency, assistant_sql
from app.services.assistant_currency import MixedCurrencies

SPENT = "(type = 'expense' OR (type = 'transfer' AND classification = 'expense'))"
THIS_MONTH = "day >= date_trunc('month', current_date) AND day < current_date + interval '1 month'"
MONTHS = (
    "WITH m AS (SELECT date_trunc('month', day)::date AS mes, currency, SUM(amount) AS total "
    "FROM transactions GROUP BY 1, 2) "
)
FLOWS = (
    "WITH i AS (SELECT currency, SUM(amount) t FROM transactions WHERE type = 'income' GROUP BY 1), "
    "g AS (SELECT currency, SUM(amount) t FROM transactions WHERE type = 'expense' GROUP BY 1) "
)
BY_CURRENCY = (
    "WITH c AS (SELECT category, SUM(amount) t FROM transactions WHERE currency = 'COP' GROUP BY 1), "
    "u AS (SELECT category, SUM(amount) t FROM transactions WHERE currency = 'USD' GROUP BY 1) "
)

ACCEPTED = [
    # Grouped by the currency: by name, by position, by alias, and through a subquery or a CTE.
    f"SELECT currency, SUM(amount) AS total FROM transactions WHERE {SPENT} AND {THIS_MONTH} GROUP BY currency",
    "SELECT date_trunc('month', day)::date AS month, currency, SUM(amount) AS total "
    "FROM llm.transactions GROUP BY 1, 2",
    "SELECT t.currency AS moneda, AVG(t.amount) FROM transactions t GROUP BY moneda",
    "SELECT currency, SUM(total) FROM (SELECT category, currency, SUM(amount) total FROM transactions "
    "GROUP BY 1, 2) x GROUP BY 1",
    "WITH m AS (SELECT currency, SUM(amount) AS t FROM transactions GROUP BY 1) SELECT * FROM m",
    "SELECT currency, SUM(balance) FROM accounts WHERE include_in_balance AND archived = false "
    "AND type NOT IN ('loan') GROUP BY 1",
    "SELECT CASE WHEN currency = 'USD' THEN 'dolares' ELSE 'pesos' END AS moneda, SUM(amount) "
    "FROM transactions GROUP BY 1",
    "SELECT currency, SUM(CASE WHEN type = 'income' THEN amount ELSE -amount END) AS neto "
    "FROM transactions GROUP BY currency",
    "SELECT currency, category, ROUND(100 * SUM(amount) / "
    "SUM(SUM(amount)) OVER (PARTITION BY currency), 1) FROM transactions GROUP BY 1, 2",
    # Only one currency.
    "SELECT SUM(amount) AS total_cop FROM transactions WHERE currency = 'COP' AND type = 'income'",
    "SELECT SUM(balance) AS dolares FROM accounts WHERE upper(currency) IN ('USD')",
    "SELECT 'USD' AS moneda, SUM(amount) FROM transactions WHERE NOT currency <> 'USD'",
    "SELECT MAX(x.amount) AS mayor_cop FROM (SELECT * FROM transactions WHERE currency = 'COP') x",
    "SELECT SUM(amount) FILTER (WHERE currency = 'COP') AS cop, "
    "SUM(amount) FILTER (WHERE currency = 'USD') AS usd FROM transactions",
    "SELECT SUM(CASE WHEN currency = 'COP' THEN amount ELSE 0 END) AS cop FROM transactions",
    "SELECT a.currency, SUM(t.amount) FROM transactions t JOIN accounts a ON a.name = t.account "
    "WHERE a.currency = 'USD' GROUP BY 1",
    "SELECT SUM(amount) AS cop FROM transactions WHERE account IN (SELECT name FROM accounts WHERE currency = 'COP')",
    "SELECT 'COP' AS moneda, SUM(amount) FROM transactions WHERE currency = 'COP' "
    "UNION ALL SELECT 'USD', SUM(amount) FROM transactions WHERE currency = 'USD'",
    "SELECT SUM(amount) AS cop FROM transactions WHERE account NOT IN (SELECT name FROM accounts "
    "WHERE currency = 'USD')",
    # In pesos, with the column of the view and the dollars that had no rate.
    "SELECT SUM(amount_cop) AS total_cop, COUNT(amount) FILTER (WHERE amount_cop IS NULL) AS sin_trm FROM transactions",
    "SELECT category, SUM(amount_cop) AS total_cop, SUM(amount) FILTER (WHERE amount_cop IS NULL) AS usd_sin_trm "
    "FROM transactions GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
    "SELECT day, merchant, amount, currency, amount_cop FROM transactions ORDER BY amount_cop DESC LIMIT 5",
    "SELECT SUM(amount_cop) AS total_cop FROM transactions WHERE currency = 'COP'",
    "SELECT name, balance_cop FROM accounts ORDER BY balance_cop DESC",
    "SELECT SUM(balance_cop) AS total_cop FROM accounts WHERE include_in_balance",
    # The first of each currency.
    "SELECT DISTINCT ON (currency) currency, category, SUM(amount) AS total FROM transactions "
    "GROUP BY currency, category "
    "ORDER BY currency, total DESC",
    "SELECT * FROM (SELECT currency, category, "
    "SUM(amount) AS total, ROW_NUMBER() OVER (PARTITION BY currency ORDER BY SUM(amount) DESC) "
    "AS n FROM transactions GROUP BY 1, 2) r WHERE n <= 3 ORDER BY currency, n",
    "SELECT currency, category, SUM(amount) AS total FROM transactions GROUP BY 1, 2 ORDER BY 3 DESC",
    "SELECT category, SUM(amount) AS total_cop FROM transactions WHERE currency = 'COP' GROUP BY 1 "
    "ORDER BY 2 DESC LIMIT 1",
    "SELECT day, merchant, amount, currency FROM transactions ORDER BY day DESC, amount DESC LIMIT 10",
    "SELECT account, currency, SUM(amount) FROM transactions GROUP BY account, currency ORDER BY 3 DESC",
    "SELECT currency, SUM(amount) FROM transactions GROUP BY currency ORDER BY SUM(amount) DESC LIMIT 2",
    "SELECT category, currency, SUM(amount) total FROM transactions GROUP BY 1, 2 "
    "ORDER BY currency, total DESC LIMIT 100",
    "SELECT currency, string_agg(merchant, ', ' ORDER BY amount DESC) FROM transactions GROUP BY currency",
    "(SELECT currency, merchant, amount FROM transactions WHERE currency = 'COP' "
    "ORDER BY amount DESC LIMIT 5) UNION ALL "
    "(SELECT currency, merchant, amount FROM transactions WHERE currency = 'USD' ORDER BY amount DESC LIMIT 5)",
    # Compared and combined within a currency.
    MONTHS + "SELECT mes, currency, total - LAG(total) OVER (PARTITION BY currency ORDER BY mes) AS dif "
    "FROM m ORDER BY mes",
    MONTHS + "SELECT a.currency, a.total, b.total AS antes, (a.total - b.total) / NULLIF(b.total, 0) * 100 AS pct "
    "FROM m a "
    "JOIN m b ON a.currency = b.currency AND b.mes = a.mes - interval '1 month'",
    FLOWS + "SELECT COALESCE(i.currency, g.currency) AS currency, COALESCE(i.t, 0) - COALESCE(g.t, 0) AS neto "
    "FROM i FULL JOIN g ON i.currency = g.currency",
    FLOWS + "SELECT currency, i.t - g.t AS neto FROM i JOIN g USING (currency)",
    "SELECT t.day, t.amount, t.currency FROM transactions t JOIN (SELECT currency, MAX(amount) m "
    "FROM transactions GROUP BY 1) x "
    "ON x.m = t.amount AND x.currency = t.currency",
    "SELECT merchant, amount, currency FROM transactions t WHERE NOT EXISTS "
    "(SELECT 1 FROM transactions o WHERE o.amount > t.amount AND o.currency = t.currency)",
    # What each amount is in, said in the row.
    "SELECT name, currency, balance FROM accounts",
    "SELECT * FROM transactions ORDER BY day DESC LIMIT 10",
    "SELECT day, amount, currency, target_amount, target_currency FROM transactions WHERE target_amount IS NOT NULL",
    "SELECT concat(category, ': ', SUM(amount), ' ', currency) FROM transactions GROUP BY category, currency",
    # No figure in the currency of an account.
    "SELECT COUNT(*) FROM transactions",
    "SELECT category, COUNT(amount) FROM transactions GROUP BY 1 ORDER BY 2 DESC LIMIT 5",
    "SELECT MAX(day), MIN(day) FROM transactions",
    "SELECT day, merchant, amount, currency FROM transactions WHERE merchant ILIKE '%rappi%' "
    "ORDER BY day DESC LIMIT 20",
    "SELECT SUM(total_usdt) AS usdt, SUM(total_cop) AS cop, COUNT(*) FILTER (WHERE trm IS NULL) "
    "FROM crypto_trades WHERE side = 'buy'",
    "SELECT pair, SUM(quantity * price) AS total_usdt FROM crypto_trades GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
    "SELECT asset, SUM(value_usd) AS valor_usd FROM crypto_balances WHERE day = (SELECT MAX(day) "
    "FROM crypto_balances) GROUP BY 1",
    "SELECT AVG(value) FROM fx_rates",
    "SELECT SUM(total_cop) / NULLIF(SUM(total_usdt), 0) AS trm_promedio FROM crypto_trades WHERE side = 'buy'",
    "SELECT day, pair, side, quantity, price, total_usdt, total_cop FROM crypto_trades ORDER BY day DESC LIMIT 20",
    "SELECT SUM(value_usd) * (SELECT value FROM fx_rates ORDER BY day DESC LIMIT 1) AS cop FROM crypto_balances",
    # Envelopes have the currency of their account; budgets are in pesos.
    "SELECT currency, SUM(held) FROM envelopes WHERE NOT archived GROUP BY currency",
    "SELECT name, currency, held, target_amount - held AS falta FROM envelopes",
    "SELECT currency, envelope, SUM(amount) FROM envelope_entries GROUP BY 1, 2",
    "SELECT a.name, a.currency, a.balance - COALESCE(SUM(e.held), 0) AS libre FROM accounts a "
    "LEFT JOIN envelopes e ON e.account = a.name GROUP BY a.name, a.currency, a.balance",
    "SELECT b.category, t.currency, b.limit_amount, SUM(t.amount) AS gastado FROM budgets b LEFT JOIN transactions t "
    "ON t.category = b.category GROUP BY 1, 2, 3",
    "SELECT category, limit_amount FROM budgets ORDER BY limit_amount DESC LIMIT 5",
    "SELECT b.category, b.limit_amount - SUM(t.amount) AS queda_cop FROM budgets b JOIN transactions t "
    "ON t.category = b.category WHERE t.currency = 'COP' GROUP BY b.category, b.limit_amount",
]

LABEL = "Incluye en el SELECT la columna currency"

REFUSED = [
    # The two that production wrote.
    (f"SELECT SUM(amount) AS total_gasto FROM transactions WHERE {SPENT} AND {THIS_MONTH}", "GROUP BY"),
    (
        f"SELECT category, SUM(amount) AS total FROM transactions WHERE {SPENT} GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
        "DISTINCT ON",
    ),
    ("SELECT AVG(amount) FROM llm.transactions", "GROUP BY"),
    ("SELECT MAX(amount) FROM transactions WHERE type = 'expense'", "GROUP BY"),
    ("SELECT SUM(balance) FROM accounts WHERE include_in_balance", "GROUP BY"),
    ("SELECT account, SUM(amount) FROM transactions GROUP BY account", "GROUP BY"),
    ("SELECT SUM(target_amount) FROM transactions", "GROUP BY"),
    ("SELECT currency, SUM(COALESCE(target_amount, amount)) FROM transactions GROUP BY currency", "GROUP BY"),
    ("SELECT SUM(amount) OVER () FROM transactions", "GROUP BY"),
    ("SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY amount) FROM transactions", "GROUP BY"),
    ("SELECT COALESCE(ROUND(SUM(amount)::numeric, 2), 0) FROM transactions", "GROUP BY"),
    ("SELECT category FROM transactions GROUP BY category HAVING SUM(amount) > 100000", "GROUP BY"),
    # Filters and branches that do not settle the currency.
    ("SELECT SUM(amount) FROM transactions WHERE currency IN ('COP', 'USD')", "GROUP BY"),
    ("SELECT SUM(amount) FROM transactions WHERE currency = 'COP' OR type = 'income'", "GROUP BY"),
    ("SELECT SUM(CASE WHEN type = 'income' THEN amount ELSE -amount END) FROM transactions", "GROUP BY"),
    ("SELECT SUM(CASE WHEN currency = 'USD' THEN amount ELSE amount END) FROM transactions", "GROUP BY"),
    ("SELECT category, currency, SUM(amount) FROM transactions GROUP BY ROLLUP (category, currency)", "GROUP BY"),
    # In a subquery, a CTE or a union.
    ("SELECT * FROM (SELECT SUM(amount) AS t FROM transactions) x", "GROUP BY"),
    ("WITH m AS (SELECT day, amount AS a FROM transactions) SELECT SUM(a) FROM m", "GROUP BY"),
    ("WITH m AS (SELECT currency, SUM(amount) AS t FROM transactions GROUP BY 1) SELECT SUM(t) FROM m", "GROUP BY"),
    ("SELECT SUM(a) FROM (SELECT amount AS a FROM transactions UNION ALL SELECT balance FROM accounts) x", "GROUP BY"),
    ("SELECT name FROM accounts WHERE balance > (SELECT AVG(balance) FROM accounts)", "GROUP BY"),
    (
        "SELECT (SELECT SUM(balance) FROM accounts WHERE currency = 'COP') + "
        "(SELECT SUM(balance) FROM accounts WHERE currency = 'USD')",
        "GROUP BY",
    ),
    # Converted by hand: rows without a rate are lost, or dollars are added up as pesos.
    *(
        (sql, "amount_cop de transactions")
        for sql in (
            "SELECT SUM(CASE WHEN currency = 'USD' THEN amount * fx_rate ELSE amount END) AS total_cop "
            "FROM transactions",
            "SELECT SUM(amount * COALESCE(fx_rate, 1)) AS total_cop FROM transactions",
            "SELECT SUM(COALESCE(amount * trm, amount)) AS total_cop FROM transactions",
            "SELECT SUM(t.amount * COALESCE(f.value, 1)) AS total_cop FROM transactions t "
            "LEFT JOIN fx_rates f ON f.day = t.day AND f.currency = t.currency",
            "SELECT SUM(CASE WHEN t.currency = 'USD' THEN t.amount * f.value ELSE t.amount END) AS total_cop "
            "FROM transactions t LEFT JOIN fx_rates f ON f.day = t.day AND f.currency = 'USD'",
            "SELECT SUM(t.amount * f.value) AS total_cop FROM transactions t "
            "JOIN fx_rates f ON f.day = t.day AND f.currency = t.currency",
            "SELECT t.currency, SUM(t.amount) FROM transactions t JOIN fx_rates f ON f.day = t.day GROUP BY 1",
            "WITH trm AS (SELECT value FROM fx_rates ORDER BY day DESC LIMIT 1) SELECT SUM(CASE WHEN currency = 'USD' "
            "THEN balance * (SELECT value FROM trm) ELSE balance END) AS total_cop FROM accounts",
        )
    ),
    # In pesos, without saying what is missing.
    ("SELECT SUM(amount_cop) AS total_cop FROM transactions", "AS sin_trm al SELECT"),
    ("SELECT merchant, amount_cop FROM transactions ORDER BY amount_cop DESC NULLS LAST LIMIT 5", "NULLS FIRST"),
    ("SELECT merchant, amount_cop FROM transactions ORDER BY amount_cop LIMIT 5", "NULLS FIRST"),
    # Rankings that leave a currency out.
    (
        "SELECT category, currency, SUM(amount) AS total FROM transactions GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 1",
        "DISTINCT ON",
    ),
    (
        "SELECT category, currency, SUM(amount) AS total FROM transactions GROUP BY 1, 2 "
        "ORDER BY currency, total DESC LIMIT 1",
        "DISTINCT ON",
    ),
    ("SELECT merchant, amount, currency FROM transactions ORDER BY amount DESC LIMIT 5", "DISTINCT ON"),
    (
        "SELECT DISTINCT ON (currency) currency, amount FROM transactions ORDER BY currency, amount DESC LIMIT 1",
        "DISTINCT ON",
    ),
    (
        "SELECT DISTINCT ON (category) category, currency, amount FROM transactions ORDER BY category, amount DESC",
        "DISTINCT ON",
    ),
    (
        "SELECT currency, category, RANK() OVER (ORDER BY SUM(amount) DESC) FROM transactions GROUP BY 1, 2",
        "DISTINCT ON",
    ),
    *(
        (sql, "DISTINCT ON")
        for sql in (
            "SELECT merchant, amount, currency FROM transactions ORDER BY amount DESC",
            "SELECT merchant, amount, currency FROM transactions ORDER BY amount DESC LIMIT 200",
            "SELECT type, merchant, currency, amount FROM transactions ORDER BY type, amount DESC LIMIT 5",
            "SELECT * FROM (SELECT category, currency, SUM(amount) AS t FROM transactions GROUP BY 1, 2 "
            "ORDER BY t DESC) x LIMIT 5",
            "WITH g AS (SELECT category, currency, SUM(amount) AS t FROM transactions GROUP BY 1, 2 "
            "ORDER BY currency, 3 DESC) "
            "SELECT * FROM g LIMIT 1",
            "SELECT category, currency, SUM(amount) FROM transactions GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 200",
            "SELECT currency, SUM(amount) FROM transactions GROUP BY currency LIMIT 1",
            "SELECT (array_agg(merchant ORDER BY amount DESC))[1] AS mayor FROM transactions",
            "SELECT string_agg(merchant, ', ' ORDER BY amount DESC) FROM transactions",
        )
    ),
    # Comparisons between currencies.
    (
        "SELECT merchant, amount, currency FROM transactions WHERE amount >= ALL (SELECT amount "
        "FROM transactions)",
        "Compara",
    ),
    (
        "SELECT merchant, amount, currency FROM transactions t WHERE NOT EXISTS "
        "(SELECT 1 FROM transactions o WHERE o.amount > t.amount)",
        "Compara",
    ),
    (
        "SELECT merchant, currency, amount FROM transactions "
        "WHERE amount > (SELECT AVG(amount) FROM transactions WHERE currency = 'COP')",
        "Compara",
    ),
    # Separated, but nothing says which is which.
    ("SELECT SUM(amount) AS total FROM transactions GROUP BY currency", LABEL),
    *(
        (sql, LABEL)
        for sql in (
            "SELECT name, balance FROM accounts",
            "SELECT merchant, amount FROM transactions ORDER BY day DESC LIMIT 10",
            "SELECT SUM(amount) FROM transactions WHERE currency = 'USD'",
            "SELECT 'USD' AS currency, SUM(amount) FROM transactions WHERE currency = 'COP'",
            "SELECT SUM(amount) AS total_cop FROM transactions WHERE currency = 'USD'",
            "SELECT merchant, amount * 4000 AS total_cop FROM transactions WHERE currency = 'USD'",
            "SELECT currency, amount AS amount_cop FROM transactions",
            "SELECT day, amount, currency, target_amount FROM transactions WHERE fx_rate IS NOT NULL",
            "SELECT 'gastos' AS tipo, SUM(amount) FROM transactions WHERE currency = 'COP' "
            "UNION ALL SELECT 'otros', SUM(amount) FROM transactions WHERE currency = 'USD'",
            "SELECT to_char(SUM(amount), 'FM999,999,999') AS total FROM transactions GROUP BY currency",
            "SELECT concat(category, ': ', SUM(amount)) FROM transactions GROUP BY category, currency",
            "SELECT category, SUM(amount)::text AS total FROM transactions GROUP BY category, currency",
            "SELECT SUM(total_usdt) AS total FROM crypto_trades",
            "SELECT name, held FROM envelopes",
            "SELECT currency AS a, amount AS total, target_amount AS total FROM transactions",
        )
    ),
    # Both currencies in one column.
    *(
        (sql, "mezcla COP y USD")
        for sql in (
            BY_CURRENCY + "SELECT c.category, COALESCE(c.t, u.t) AS total_cop FROM c FULL JOIN u "
            "ON c.category = u.category",
            BY_CURRENCY + "SELECT category, COALESCE(c.t, 0) + COALESCE(u.t, 0) AS total_cop FROM c FULL "
            "JOIN u USING (category)",
            "SELECT category, COALESCE(SUM(amount) FILTER (WHERE currency = 'COP'), "
            "SUM(amount) FILTER (WHERE currency = 'USD')) "
            "AS total_cop FROM transactions GROUP BY 1",
        )
    ),
    # Envelopes can be in dollars, and budgets cannot.
    ("SELECT SUM(held) FROM envelopes", "GROUP BY"),
    ("SELECT envelope, SUM(amount) FROM envelope_entries GROUP BY 1", "GROUP BY"),
    *(
        (
            f"SELECT b.category, t.currency, {what} FROM budgets b JOIN transactions t "
            f"ON t.category = b.category {rest}",
            "gastado_cop",
        )
        for what, rest in (
            ("b.limit_amount - SUM(t.amount) AS queda", "GROUP BY 1, 2, b.limit_amount"),
            ("SUM(t.amount) > b.limit_amount AS excedido", "GROUP BY 1, 2, b.limit_amount"),
            ("SUM(t.amount) * 100 / b.limit_amount AS pct", "GROUP BY 1, 2, b.limit_amount"),
            ("COUNT(*)", "GROUP BY 1, 2, b.limit_amount HAVING SUM(t.amount) > b.limit_amount"),
        )
    ),
    (
        "SELECT b.category, b.limit_amount, SUM(t.amount) AS gastado FROM budgets b JOIN transactions t "
        "ON t.category = b.category GROUP BY 1, 2",
        "gastado_cop",
    ),
    (
        "WITH g AS (SELECT category, currency, SUM(amount) AS gastado FROM transactions GROUP BY 1, 2) "
        "SELECT b.category FROM budgets b JOIN g ON g.category = b.category WHERE g.gastado > b.limit_amount",
        "gastado_cop",
    ),
]


@pytest.mark.parametrize("sql", ACCEPTED)
def test_figures_in_one_currency_are_accepted(sql):
    assistant_currency.check(assistant_sql.check(sql))


@pytest.mark.parametrize(("sql", "fix"), REFUSED)
def test_figures_that_mix_currencies_are_refused_with_the_way_to_fix_them(sql, fix):
    tree = assistant_sql.check(sql)
    with pytest.raises(MixedCurrencies) as refusal:
        assistant_currency.check(tree)
    assert fix in str(refusal.value)


# For each hint, the statement it was given for and what the model writes when it does what the hint says.
FOLLOWED = [
    (
        assistant_currency.GROUP_FIX,
        "SELECT SUM(amount) AS total FROM transactions",
        [
            "SELECT currency, SUM(amount) AS total FROM transactions GROUP BY currency",
            "SELECT SUM(amount_cop) AS total_cop, COUNT(amount) FILTER (WHERE amount_cop IS NULL) AS sin_trm "
            "FROM transactions",
        ],
    ),
    (
        assistant_currency.GROUP_FIX,
        "SELECT SUM(balance) FROM accounts",
        [
            "SELECT currency, SUM(balance) FROM accounts GROUP BY currency",
            "SELECT SUM(balance_cop) AS total_cop FROM accounts",
        ],
    ),
    (
        assistant_currency.RANKING_FIX,
        "SELECT merchant, currency, amount FROM transactions ORDER BY amount DESC LIMIT 5",
        [
            "SELECT DISTINCT ON (currency) currency, merchant, amount FROM transactions ORDER BY currency, amount DESC",
            "SELECT * FROM (SELECT merchant, amount, currency, ROW_NUMBER() OVER (PARTITION BY currency "
            "ORDER BY amount DESC) "
            "AS n FROM transactions) x WHERE n <= 5 ORDER BY currency, n",
        ],
    ),
    (
        assistant_currency.BUDGET_FIX,
        "SELECT b.category, b.limit_amount, SUM(t.amount) AS gastado FROM budgets b LEFT JOIN transactions t "
        "ON t.category = b.category GROUP BY 1, 2",
        [
            "SELECT b.category, b.limit_amount, "
            "SUM(t.amount_cop) AS gastado_cop, COUNT(t.amount) FILTER (WHERE t.amount_cop "
            "IS NULL) AS sin_trm FROM budgets b LEFT JOIN transactions t ON t.category = b.category GROUP BY 1, 2",
        ],
    ),
    (
        assistant_currency.CONVERSION_FIX,
        "SELECT SUM(balance * 1.0 * (SELECT MAX(value) FROM fx_rates)) FROM accounts WHERE currency = 'USD'",
        [
            "SELECT SUM(balance_cop) AS total_cop FROM accounts WHERE currency = 'USD'",
            "SELECT currency, SUM(held) FROM envelopes GROUP BY currency",
        ],
    ),
    (
        assistant_currency.COMPARE_FIX,
        "SELECT a.merchant FROM transactions a JOIN transactions b ON a.amount > b.amount",
        [
            "SELECT a.merchant FROM transactions a JOIN transactions b ON a.amount > b.amount "
            "AND a.currency = b.currency",
            "SELECT a.merchant FROM transactions a JOIN transactions b ON a.amount_cop > b.amount_cop",
        ],
    ),
    (
        assistant_currency.MISSING_FIX,
        "SELECT category, SUM(amount_cop) AS total_cop FROM transactions GROUP BY 1",
        [
            "SELECT category, SUM(amount_cop) AS total_cop, COUNT(amount) FILTER (WHERE amount_cop IS NULL) AS sin_trm "
            "FROM transactions GROUP BY 1",
        ],
    ),
    (
        assistant_currency.NULLS_FIX,
        "SELECT day, amount_cop FROM transactions ORDER BY amount_cop DESC NULLS LAST LIMIT 5",
        ["SELECT day, amount_cop FROM transactions ORDER BY amount_cop DESC NULLS FIRST LIMIT 5"],
    ),
    (
        assistant_currency.LABEL_FIX,
        "SELECT day, target_amount AS total FROM transactions WHERE currency = 'COP'",
        [
            "SELECT day, target_amount AS total, target_currency FROM transactions WHERE currency = 'COP'",
            "SELECT day, target_amount AS total_usd FROM transactions WHERE currency = 'COP'",
        ],
    ),
]


@pytest.mark.parametrize(("hint", "refused", "followed"), FOLLOWED)
def test_doing_what_a_hint_says_gives_a_statement_that_is_accepted(hint, refused, followed):
    with pytest.raises(MixedCurrencies) as refusal:
        assistant_currency.check(assistant_sql.check(refused))
    assert str(refusal.value).endswith(hint)
    for sql in followed:
        assistant_currency.check(assistant_sql.check(sql))


def nested(depth):
    sql = "SELECT account FROM transactions"
    for _ in range(depth):
        sql = f"SELECT account FROM transactions WHERE account IN ({sql})"
    return sql


@pytest.mark.parametrize(
    "sql",
    [
        nested(12),
        "SELECT COUNT(*) FROM " + ", ".join(f"transactions t{i}" for i in range(12)),
        "SELECT SUM(a0.balance) OVER (PARTITION BY a0.currency) FROM " + ", ".join(f"accounts a{i}" for i in range(12)),
        "WITH c0 AS (SELECT currency x0 FROM accounts), "
        + ", ".join(f"c{i} AS (SELECT c{i - 1}.*, a.currency x{i} FROM c{i - 1}, accounts a)" for i in range(1, 20))
        + " SELECT * FROM c19",
    ],
)
def test_a_statement_that_takes_too_long_to_check_is_refused_soon(sql):
    tree = assistant_sql.check(sql)
    started = time.monotonic()
    with pytest.raises(MixedCurrencies, match="demasiado compleja"):
        assistant_currency.check(tree)
    assert time.monotonic() - started < 1


def test_the_views_that_the_checks_assume_are_the_ones_of_the_migration():
    path = Path(__file__).parents[1] / "migrations/versions/c3d8f1a7e265_assistant_amounts_in_pesos.py"
    spec = importlib.util.spec_from_file_location("amounts_in_pesos", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    created = [sqlglot.parse_one(statement, read="postgres") for statement in migration.NEW_VIEWS]

    before = [sqlglot.parse_one(statement, read="postgres") for statement in migration.OLD_VIEWS.values()]
    assert [view.this.name for view in created] == list(migration.OLD_VIEWS)
    for view, old in zip(created, before, strict=True):
        columns, kept = view.expression.named_selects, old.expression.named_selects
        assert columns[: len(kept)] == kept and len(columns) > len(kept)
        assert set(columns) == set(assistant_currency.VIEWS[view.this.name].columns)
