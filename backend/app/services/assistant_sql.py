"""Checking and running the SQL that the language model writes.

The database role is what really limits the assistant (it can only select from the views of the `llm` schema).
These checks are a second wall: they refuse anything but one plain SELECT over those views, with a short list of
harmless functions, and they run it in a read-only transaction with a timeout and a cap on the rows.
"""

import datetime as dt
import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import sqlglot
from sqlalchemy import Engine, text
from sqlglot import expressions as exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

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
# The only types a value may be cast to. Others can look up catalog objects by name (`regclass`, `regrole`...).
SAFE_TYPES = frozenset(
    {
        exp.DType.SMALLINT, exp.DType.INT, exp.DType.BIGINT, exp.DType.DECIMAL, exp.DType.FLOAT, exp.DType.DOUBLE,
        exp.DType.TEXT, exp.DType.VARCHAR, exp.DType.CHAR, exp.DType.BPCHAR, exp.DType.BOOLEAN, exp.DType.DATE,
        exp.DType.TIME, exp.DType.TIMETZ, exp.DType.TIMESTAMP, exp.DType.TIMESTAMPTZ, exp.DType.INTERVAL,
    }
)  # fmt: skip
# Keywords that PostgreSQL runs as functions but sqlglot reads as plain columns when they are not quoted.
KEYWORD_FUNCTIONS = frozenset({"user", "current_role", "system_user"})


class UnsafeSql(ValueError):
    """The statement is not a plain read over the assistant's views."""


def _folded(identifier: exp.Expression | None) -> str:
    """The name as PostgreSQL resolves it: only what is not quoted is lowercased, and only its ASCII letters."""
    if identifier is None:
        return ""
    if identifier.args.get("quoted"):
        return identifier.name
    return "".join(char.lower() if char.isascii() else char for char in identifier.name)


def _is_safe_type(kind: exp.Expression | None) -> bool:
    if not isinstance(kind, exp.DataType):
        return False
    if kind.this == exp.DType.ARRAY:
        return bool(kind.expressions) and all(_is_safe_type(item) for item in kind.expressions)
    return kind.this in SAFE_TYPES


def _check_tables(tree: exp.Expression) -> None:
    """Refuse every table that is neither a view of the assistant nor a CTE that is visible where it is read.

    The only WITH is the one that opens the statement (`check` makes sure of it), so its names are visible in the
    whole statement, except inside a CTE: there only the ones defined before it are, not itself nor the later ones.
    """
    opening = tree.args.get("with_")
    ctes = opening.expressions if opening else []
    names = [_folded(cte.args["alias"].this) for cte in ctes]
    for table in tree.find_all(exp.Table):
        if table.catalog:
            raise UnsafeSql("only the views of the assistant's schema may be read")
        name, schema = _folded(table.this), _folded(table.args.get("db"))
        if isinstance(table.this, exp.Identifier):  # and not a function
            reader = table.find_ancestor(exp.CTE)
            visible = names if reader is None else names[: reader.index]
            if name in VIEWS and schema in ("", SCHEMA) or not schema and name in visible:
                continue
        raise UnsafeSql(f"{table.sql(dialect='postgres')} may not be read")


def check(sql: str) -> exp.Expression:
    """Parse the statement and refuse anything that is not one SELECT over the `llm` views."""
    if not sql or not sql.strip():
        raise UnsafeSql("empty statement")
    if len(sql) > MAX_SQL_LENGTH:
        raise UnsafeSql("statement too long")
    if "--" in sql or "/*" in sql:
        raise UnsafeSql("comments are not allowed")
    # What sqlglot and PostgreSQL do not split alike, so that one would read as a text what the other one runs: the
    # comments and tags of templates, escapes with a backslash, and texts between dollars (`a$b$` is a name there).
    if re.search(r"\{[#%{]|\\|\$\w*\$", sql):
        raise UnsafeSql("templates, backslashes and dollar quotes are not allowed")
    try:
        tokens = sqlglot.tokenize(sql, read="postgres")
        statements = sqlglot.parse(sql, read="postgres")
    except SqlglotError as error:
        raise UnsafeSql(f"it does not parse: {str(error)[:120]}") from error
    statements = [statement for statement in statements if statement is not None]
    if len(statements) != 1:
        raise UnsafeSql("exactly one statement is allowed")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Subquery)):
        raise UnsafeSql("only SELECT is allowed")
    # Looked for in the tokens because sqlglot merges `WITH a ... (WITH b ...)` into one, which loses the scope of `b`.
    if any(a.token_type == TokenType.L_PAREN and b.token_type == TokenType.WITH for a, b in zip(tokens, tokens[1:])):
        raise UnsafeSql("WITH is only allowed at the start of the statement")

    for node in tree.walk():
        if isinstance(node, FORBIDDEN_NODES):
            raise UnsafeSql(f"{type(node).__name__} is not allowed")
        if isinstance(node, (exp.Select, exp.Union)) and node.args.get("locks"):
            raise UnsafeSql("row locks are not allowed")
        if isinstance(node, (exp.Parameter, exp.Placeholder, exp.SessionParameter)):
            raise UnsafeSql("parameters are not allowed")
        if isinstance(node, exp.With) and node.args.get("recursive"):
            raise UnsafeSql("recursive queries are not allowed")
        if isinstance(node, exp.Cast) and not _is_safe_type(node.args.get("to")):
            raise UnsafeSql(f"the type {node.args['to'].sql(dialect='postgres')} is not allowed")
        if isinstance(node, exp.Column) and not node.table and not node.this.args.get("quoted"):
            if _folded(node.this) in KEYWORD_FUNCTIONS:
                raise UnsafeSql(f"the function {node.name} is not allowed")

    _check_tables(tree)
    # `(x).f` is another way to write the call `f(x)`, and `schema.f(x)` may be a function that is not the built-in one.
    if tree.find(exp.Dot):
        raise UnsafeSql("fields of an expression and qualified functions are not allowed")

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


def with_limit(sql: str, limit: int = MAX_ROWS) -> str:
    """The statement wrapped so that it can never return more than `limit` rows."""
    return f"SELECT * FROM ({sql.strip().rstrip(';')}) AS assistant_query LIMIT {limit}"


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
    return run_all(engine, [sql])[0]


def run_all(
    engine: Engine, statements: Sequence[str], limit: int = MAX_ROWS
) -> list[tuple[list[str], list[list[Any]]]]:
    """Check the statements and execute them in one read-only transaction, which saves trips to the database."""
    for sql in statements:
        check(sql)
    results = []
    with engine.connect() as connection:
        try:
            connection.execute(text("SET TRANSACTION READ ONLY"))
            # The names without a schema must mean the views, whatever the role or the pooler has configured.
            connection.execute(text(f"SET LOCAL search_path = {SCHEMA}"))
            connection.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
            for sql in statements:
                result = connection.execute(text(with_limit(sql, limit)))
                columns = list(result.keys())
                results.append((columns, [[_plain(value) for value in row] for row in result.fetchall()]))
        finally:
            connection.rollback()
    return results
