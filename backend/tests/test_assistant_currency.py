import pytest

from app.services import assistant_currency, assistant_sql
from app.services.assistant_currency import MixedCurrencies

SPENT = "(type = 'expense' OR (type = 'transfer' AND classification = 'expense'))"
THIS_MONTH = "day >= date_trunc('month', current_date) AND day < current_date + interval '1 month'"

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
    "SELECT SUM(amount) FROM transactions WHERE currency = 'COP' AND type = 'income'",
    "SELECT SUM(balance) FROM accounts WHERE upper(currency) IN ('USD')",
    "SELECT SUM(amount) FROM transactions WHERE NOT currency <> 'USD'",
    "SELECT MAX(x.amount) FROM (SELECT * FROM transactions WHERE currency = 'COP') x",
    "SELECT SUM(amount) FILTER (WHERE currency = 'COP') AS cop, "
    "SUM(amount) FILTER (WHERE currency = 'USD') AS usd FROM transactions",
    "SELECT SUM(CASE WHEN currency = 'COP' THEN amount ELSE 0 END) AS cop FROM transactions",
    "SELECT SUM(t.amount) FROM transactions t JOIN accounts a ON a.name = t.account WHERE a.currency = 'USD'",
    "SELECT SUM(amount) FROM transactions WHERE account IN (SELECT name FROM accounts WHERE currency = 'COP')",
    "SELECT 'COP' AS moneda, SUM(amount) FROM transactions WHERE currency = 'COP' "
    "UNION ALL SELECT 'USD', SUM(amount) FROM transactions WHERE currency = 'USD'",
    "SELECT a.name, a.currency, x.total FROM accounts a LEFT JOIN LATERAL (SELECT SUM(t.amount) AS total "
    "FROM transactions t WHERE t.account = a.name AND t.currency = a.currency) x ON true",
    # Converted with the TRM.
    "SELECT SUM(CASE WHEN t.currency = 'USD' THEN t.amount * f.value ELSE t.amount END) FROM transactions t "
    "LEFT JOIN fx_rates f ON f.day = t.day AND f.currency = 'USD'",
    "SELECT SUM(t.amount * COALESCE(f.value, 1)) FROM transactions t LEFT JOIN fx_rates f ON f.day = t.day "
    "AND f.currency = t.currency",
    "SELECT SUM(CASE currency WHEN 'COP' THEN balance ELSE balance * (SELECT value FROM fx_rates "
    "ORDER BY day DESC LIMIT 1) END) "
    "FROM accounts",
    "SELECT SUM(t.amount * f.value) FROM transactions t JOIN fx_rates f ON f.day = t.day "
    "AND f.currency = 'USD' WHERE t.currency = 'USD'",
    # The first of each currency.
    "SELECT DISTINCT ON (currency) currency, category, SUM(amount) AS total FROM transactions "
    "GROUP BY currency, category "
    "ORDER BY currency, total DESC",
    "SELECT * FROM (SELECT currency, category, "
    "SUM(amount) AS total, ROW_NUMBER() OVER (PARTITION BY currency ORDER BY SUM(amount) DESC) "
    "AS n FROM transactions GROUP BY 1, 2) r WHERE n <= 3 ORDER BY currency, n",
    "SELECT currency, category, SUM(amount) AS total FROM transactions GROUP BY 1, 2 ORDER BY 3 DESC",
    "SELECT category, SUM(amount) AS total FROM transactions WHERE currency = 'COP' GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
    "SELECT day, merchant, amount, currency FROM transactions ORDER BY day DESC, amount DESC LIMIT 10",
    # No figure in the currency of an account.
    "SELECT COUNT(*) FROM transactions",
    "SELECT category, COUNT(amount) FROM transactions GROUP BY 1 ORDER BY 2 DESC LIMIT 5",
    "SELECT MAX(day), MIN(day) FROM transactions",
    "SELECT day, merchant, amount, currency FROM transactions WHERE merchant ILIKE '%rappi%' "
    "ORDER BY day DESC LIMIT 20",
    "SELECT SUM(total_usdt), SUM(total_cop), COUNT(*) FILTER (WHERE trm IS NULL) FROM crypto_trades WHERE side = 'buy'",
    "SELECT pair, SUM(quantity * price) FROM crypto_trades GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
    "SELECT asset, SUM(value_usd) FROM crypto_balances WHERE day = (SELECT MAX(day) FROM crypto_balances) GROUP BY 1",
    "SELECT AVG(value) FROM fx_rates",
    # Envelopes take the currency of their account; budgets are in pesos.
    "SELECT name, account, held FROM envelopes WHERE archived = false",
    "SELECT a.currency, SUM(e.held) FROM envelopes e JOIN accounts a ON a.name = e.account GROUP BY 1",
    "SELECT a.currency, SUM(n.amount) FROM envelope_entries n JOIN envelopes e ON e.name = n.envelope "
    "LEFT JOIN accounts a ON a.name = e.account GROUP BY a.currency",
    "SELECT SUM(limit_amount) FROM budgets WHERE month = date_trunc('month', current_date)",
    "SELECT b.category, b.limit_amount - SUM(t.amount) FROM budgets b JOIN transactions t ON t.category = b.category "
    "WHERE t.currency = 'COP' GROUP BY b.category, b.limit_amount",
]

REFUSED = [
    # The two that production wrote.
    (f"SELECT SUM(amount) AS total_gasto FROM transactions WHERE {SPENT} AND {THIS_MONTH}", "GROUP BY"),
    (
        f"SELECT category, SUM(amount) AS total FROM transactions WHERE {SPENT} GROUP BY 1 ORDER BY 2 DESC LIMIT 1",
        "GROUP BY",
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
    # Conversions that multiply the pesos too, or that never use the rate.
    (
        "SELECT SUM(t.amount * f.value) FROM transactions t JOIN fx_rates f ON f.day = t.day AND f.currency = 'USD'",
        "solo multiplica los USD",
    ),
    ("SELECT SUM(t.amount) FROM transactions t LEFT JOIN fx_rates f ON f.day = t.day", "solo multiplica los USD"),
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
    # Separated, but nothing says which is which.
    ("SELECT SUM(amount) AS total FROM transactions GROUP BY currency", "Incluye currency"),
    # Envelopes can be in dollars and their view does not say it.
    ("SELECT SUM(held) FROM envelopes", "une accounts"),
    ("SELECT envelope, SUM(amount) FROM envelope_entries GROUP BY 1", "une accounts"),
    (
        "SELECT b.limit_amount - SUM(t.amount) FROM budgets b JOIN transactions t ON t.category = b.category "
        "WHERE t.currency = 'USD' GROUP BY b.limit_amount",
        "mezcla COP y USD",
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
