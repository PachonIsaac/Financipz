"""Checking and running the SQL that the language model writes.

The database role is what really limits the assistant (it can only select from the views of the `llm` schema).
These checks are a second wall: they refuse anything but one plain SELECT over those views, with a short list of
harmless functions, and they run it in a read-only transaction with a timeout and a cap on the rows.
"""

import datetime as dt
from decimal import Decimal
from typing import Any

import sqlglot
from sqlalchemy import Engine, text
from sqlglot import expressions as exp
from sqlglot.errors import SqlglotError

VIEWS = frozenset(
    {
        "accounts",
        "categories",
        "transactions",
        "budgets",
        "envelopes",
        "envelope_entries",
        "fx_rates",
        "crypto_balances",
        "crypto_trades",
    }
)
SCHEMA = "llm"
MAX_ROWS = 200
STATEMENT_TIMEOUT = "5s"
MAX_SQL_LENGTH = 4000

# Functions that only compute over their arguments. Anything else (including every function that reads files,
# calls out, sleeps or changes settings) is refused.
SAFE_FUNCTIONS = frozenset(
    {
        "sum", "count", "avg", "min", "max", "coalesce", "nullif", "greatest", "least", "abs", "round", "ceil",
        "floor", "trunc", "date_trunc", "extract", "to_char", "lower", "upper", "length", "concat", "substring",
        "trim", "ltrim", "rtrim", "replace", "left", "right", "now", "current_date", "current_timestamp",
        "date", "cast", "try_cast", "if", "case", "stddev", "variance", "median", "string_agg", "array_agg",
        "row_number", "rank", "dense_rank", "lag", "lead", "first_value", "last_value", "ntile",
        "percentile_cont", "percentile_disc", "generate_series", "date_part", "age", "bool_and", "bool_or",
        "mod", "power", "sqrt", "sign", "div",
    }
)  # fmt: skip
# `exp.Func` subclasses whose SQL name differs from the function, or that are written as operators or keywords.
SAFE_NODES = (
    exp.Sum, exp.Count, exp.Avg, exp.Min, exp.Max, exp.Coalesce, exp.Nullif, exp.Greatest, exp.Least, exp.Abs,
    exp.Round, exp.Ceil, exp.Floor, exp.DateTrunc, exp.Extract, exp.TimeToStr, exp.Lower, exp.Upper, exp.Length,
    exp.Concat, exp.ConcatWs, exp.Substring, exp.Trim, exp.Left, exp.Right, exp.Cast, exp.TryCast, exp.If,
    exp.Case, exp.CurrentDate, exp.CurrentTimestamp, exp.CurrentTime, exp.Window, exp.RowNumber, exp.Rank,
    exp.DenseRank, exp.Lag, exp.Lead, exp.FirstValue, exp.LastValue, exp.Stddev, exp.Variance, exp.Median,
    exp.GroupConcat, exp.ArrayAgg, exp.Mod, exp.Pow, exp.Sqrt, exp.Sign, exp.Date, exp.Coalesce, exp.Anonymous,
    exp.Paren, exp.Between, exp.In, exp.Exists, exp.Interval, exp.DateAdd, exp.DateSub, exp.DateDiff,
    exp.Abs, exp.Replace, exp.Quantile, exp.PercentileCont, exp.PercentileDisc, exp.GenerateSeries,
    exp.Binary, exp.Unary, exp.Distinct, exp.Filter, exp.Ntile, exp.TsOrDsToDate, exp.TimestampTrunc, exp.StrToDate, exp.Div,
)  # fmt: skip
FORBIDDEN_NODES = (
    exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create, exp.Drop, exp.Alter, exp.Command, exp.Copy,
    exp.Set, exp.Use, exp.Into, exp.Lock, exp.Transaction, exp.Commit, exp.Rollback, exp.Grant, exp.Pragma,
    exp.Describe, exp.Show, exp.Kill, exp.Analyze, exp.Values,
)  # fmt: skip


class UnsafeSql(ValueError):
    """The statement is not a plain read over the assistant's views."""


def check(sql: str) -> exp.Expression:
    """Parse the statement and refuse anything that is not one SELECT over the `llm` views."""
    if not sql or not sql.strip():
        raise UnsafeSql("empty statement")
    if len(sql) > MAX_SQL_LENGTH:
        raise UnsafeSql("statement too long")
    if "--" in sql or "/*" in sql:
        raise UnsafeSql("comments are not allowed")
    try:
        statements = sqlglot.parse(sql, read="postgres")
    except SqlglotError as error:
        raise UnsafeSql(f"it does not parse: {str(error)[:120]}") from error
    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1:
        raise UnsafeSql("exactly one statement is allowed")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery)):
        raise UnsafeSql("only SELECT is allowed")

    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise UnsafeSql(f"{type(node).__name__} is not allowed")
        if isinstance(node, (exp.Select, exp.Union)) and node.args.get("locks"):
            raise UnsafeSql("row locks are not allowed")
        if isinstance(node, (exp.Parameter, exp.Placeholder, exp.SessionParameter)):
            raise UnsafeSql("parameters are not allowed")

    cte_names = {cte.alias_or_name.lower() for cte in tree.find_all(exp.CTE)}
    for table in tree.find_all(exp.Table):
        name = table.name.lower()
        schema = table.db.lower()
        if table.catalog:
            raise UnsafeSql("only the views of the assistant's schema may be read")
        if not schema and name in cte_names:
            continue
        if schema not in ("", SCHEMA) or name not in VIEWS:
            raise UnsafeSql(f"{table.sql(dialect='postgres')} may not be read")
        if isinstance(table.this, exp.Func):
            raise UnsafeSql("table functions are not allowed")

    for func in tree.find_all(exp.Func):
        if isinstance(func, exp.Anonymous):
            name = func.name.lower()
            if name not in SAFE_FUNCTIONS:
                raise UnsafeSql(f"the function {name} is not allowed")
        elif not isinstance(func, SAFE_NODES):
            name = func.sql_name().lower()
            if name not in SAFE_FUNCTIONS:
                raise UnsafeSql(f"the function {name} is not allowed")
    return tree


def with_limit(sql: str) -> str:
    """The statement wrapped so that it can never return more than MAX_ROWS rows."""
    return f"SELECT * FROM ({sql.strip().rstrip(';')}) AS assistant_query LIMIT {MAX_ROWS}"


def _plain(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value == value.to_integral() else str(round(value, 4))
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    if value is None or isinstance(value, (int, float, bool, str)):
        return value
    return str(value)


def run(engine: Engine, sql: str) -> tuple[list[str], list[list[Any]]]:
    """Check and execute the statement; return the column names and the rows."""
    check(sql)
    with engine.connect() as connection:
        try:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            connection.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
            result = connection.execute(text(with_limit(sql)))
            columns = list(result.keys())
            rows = [[_plain(value) for value in row] for row in result.fetchall()]
        finally:
            connection.rollback()
    return columns, rows
