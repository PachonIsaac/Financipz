"""Refusing the SQL of the language model when it would mix pesos and dollars in one figure.

Accounts are in COP or USD, and the views give each amount in the currency of its account. A total, an average, a
maximum or a ranking over both currencies is a wrong number that looks right, so it is stopped here and not only
in the prompt.

How: the statement is evaluated over the *currencies* of its rows instead of over the rows. Each view is stood for by
one "world" per currency that a row of it can have, and every expression has a value in each world: money in a unit, a
constant, an exchange rate... Filters, joins and CASE drop the worlds they contradict, GROUP BY separates them, and an
aggregate that is left with more than one unit is refused. That makes `WHERE currency = 'COP'`, `GROUP BY 2`, a CASE on
the currency, a subquery or a CTE the same case, with no list of accepted shapes.

What the views do not say is settled so:
* envelopes and envelope_entries have no currency, and can be in dollars: it is the one of their account, so they have
  to be joined with accounts.
* budgets have no currency anywhere in the model: they are taken to be in COP, the base currency.
* crypto figures are in the unit their name says (USDT counts as USD) and never mix by themselves.
* accounts are matched by name, as the views only give the name. Grouping by account does not count as grouping by
  currency: names are not unique, and the figure would reach the answer without its currency.
"""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

from sqlglot import expressions as exp

from app.services.assistant_sql import MAX_ROWS

CURRENCIES = ("COP", "USD")
MAX_WORLDS = 5000

GROUP_FIX = (
    "Pon currency en el SELECT y en el GROUP BY para dar una fila por moneda (no filtres ni conviertas monedas si la "
    "pregunta no lo pide)."
)
ENVELOPE_FIX = (
    "Los sobres no tienen currency: une accounts a ON a.name = envelopes.account y pon a.currency en el SELECT y en el "
    "GROUP BY."
)
RANKING_FIX = (
    "Da el primero de cada moneda: SELECT DISTINCT ON (currency) currency, ... GROUP BY currency, ... ORDER BY "
    "currency, total DESC, sin LIMIT. Para varios por moneda, quita el LIMIT y ordena por currency, total DESC."
)
CONVERSION_FIX = (
    "La TRM solo multiplica los USD: SUM(CASE WHEN t.currency = 'USD' THEN t.amount * f.value ELSE t.amount END) con "
    "LEFT JOIN fx_rates f ON f.day = t.day AND f.currency = 'USD'. Si la pregunta no pide convertir, no uses fx_rates "
    "y agrupa por currency."
)
LABEL_FIX = "Incluye currency en el SELECT para saber en qué moneda está cada total."


class MixedCurrencies(ValueError):
    """The statement would give a figure that mixes currencies. The message, in Spanish, tells the model what to do."""


@dataclass(frozen=True)
class Value:
    """What is known of an expression in one world. `kind`: null, plain, text, key, money or rate."""

    kind: str
    text: str = ""  # text: the constant. key: which entity and currency it belongs to.
    units: frozenset[str] = frozenset()  # money: the currencies it may be in ("?" after a senseless conversion)
    total: bool = False  # money that comes out of an aggregate


NULL = Value("null")
PLAIN = Value("plain")
RATE = Value("rate")
BAD_UNIT = "?"


def _text(value: str) -> Value:
    return Value("text", value)


def _key(entity: str, currency: str) -> Value:
    return Value("key", f"{entity}:{currency}")


def _money(*units: str, total: bool = False) -> Value:
    return Value("money", units=frozenset(units), total=total)


Row = dict[str, Value]  # one row of a relation in one world; a column that is not there is plain


@dataclass(frozen=True)
class Relation:
    columns: tuple[str, ...]
    rows: tuple[Row, ...]


def _views() -> dict[str, Relation]:
    def relation(rows: Iterable[Row], *others: str) -> Relation:
        rows = tuple(rows)
        columns = tuple(rows[0]) + others
        return Relation(columns, tuple({**dict.fromkeys(others, PLAIN), **row} for row in rows))

    def transfer(source: str, target: str) -> Row:
        # The amount received and its rate are only stored when the two accounts have different currencies.
        crossed = source != target
        return {
            "currency": _text(source),
            "amount": _money(source),
            "account": _key("account", source),
            "target_account": _key("account", target),
            "target_amount": _money(target) if crossed else NULL,
            "fx_rate": RATE if crossed else NULL,
        }

    return {
        "accounts": relation(
            ({"name": _key("account", c), "currency": _text(c), "balance": _money(c)} for c in CURRENCIES),
            "type", "counterparty", "archived", "include_in_balance",
        ),
        "categories": relation([{"name": PLAIN}], "parent", "type"),
        "transactions": relation(
            (transfer(source, target) for source in CURRENCIES for target in CURRENCIES),
            "day", "type", "category", "parent_category", "merchant", "note", "classification", "source",
        ),
        "budgets": relation([{"limit_amount": _money("COP")}], "category", "month"),
        "envelopes": relation(
            (
                {
                    "name": _key("envelope", c),
                    "account": _key("account", c),
                    "held": _money(c),
                    "target_amount": _money(c),
                }
                for c in CURRENCIES
            ),
            "due_date", "repeats_yearly", "archived",
        ),
        "envelope_entries": relation(
            ({"envelope": _key("envelope", c), "amount": _money(c)} for c in CURRENCIES), "day", "note"
        ),
        # Pesos per dollar: the table only accepts USD.
        "fx_rates": relation([{"currency": _text("USD"), "value": RATE}], "day", "source"),
        "crypto_balances": relation([{"value_usd": _money("USD")}], "day", "account", "asset", "quantity"),
        "crypto_trades": relation(
            [{"price": _money("USD"), "total_usdt": _money("USD"), "total_cop": _money("COP"), "trm": RATE}],
            "day", "account", "pair", "side", "quantity", "fee", "fee_asset",
        ),
    }  # fmt: skip


VIEWS = _views()

World = dict[str, Row]  # the row that each source of a SELECT has in one world


@dataclass
class Context:
    """Where an expression is evaluated: one world, or the worlds of one group."""

    worlds: list[World]
    outer: "Context | None" = None
    peers: list["Context"] = field(default_factory=list)  # the other rows a window function sees
    ctes: dict[str, Relation] = field(default_factory=dict)
    windows: dict[str, exp.Window] = field(default_factory=dict)

    def on(self, worlds: list[World]) -> "Context":
        return Context(worlds, self.outer, [], self.ctes, self.windows)


# ---- values -------------------------------------------------------------------------------------------------


def _union(values: Iterable[Value]) -> Value:
    """The value of something that may be any of these."""
    found = {value for value in values if value != NULL}
    if not found:
        return NULL
    money = [value for value in found if value.kind == "money"]
    if money:
        return _money(*frozenset().union(*(value.units for value in money)), total=any(value.total for value in money))
    if len(found) == 1:
        return found.pop()
    return RATE if RATE in found else PLAIN


def _fix(node: exp.Expression) -> str:
    names = {column.name.lower() for column in node.find_all(exp.Column)}
    select = node.parent_select
    tables = {table.name.lower() for table in select.find_all(exp.Table)} if select else set()
    if "held" in names or (tables & {"envelopes", "envelope_entries"} and "transactions" not in tables):
        return ENVELOPE_FIX
    if "fx_rates" in tables:
        return CONVERSION_FIX
    if select and select.args.get("order") and select.args.get("limit"):  # say it all at once: attempts are few
        return RANKING_FIX
    return GROUP_FIX


def _one_unit(value: Value, node: exp.Expression) -> Value:
    if value.kind == "money" and (len(value.units) > 1 or BAD_UNIT in value.units):
        shown = node.sql(dialect="postgres")[:120]
        fix = CONVERSION_FIX if BAD_UNIT in value.units else _fix(node)
        raise MixedCurrencies(f"{shown} mezcla COP y USD en una sola cifra. {fix}")
    return value


def _convert(money: Value, *, divide: bool) -> Value:
    source, result = ("COP", "USD") if divide else ("USD", "COP")
    return _money(*(result if unit == source else BAD_UNIT for unit in money.units), total=money.total)


def _arithmetic(node: exp.Binary, left: Value, right: Value) -> Value:
    if NULL in (left, right):
        return NULL
    kinds = {left.kind, right.kind}
    if isinstance(node, (exp.Add, exp.Sub)):
        return _one_unit(_union((left, right)), node) if kinds == {"money"} else _union((left, right))
    if kinds == {"money"}:  # a proportion
        _one_unit(_union((left, right)), node)
        return PLAIN
    if kinds == {"money", "rate"}:
        if isinstance(node, exp.Mul):
            return _convert(left if left.kind == "money" else right, divide=False)
        return _convert(left, divide=True) if left.kind == "money" else PLAIN
    if isinstance(node, exp.Div) and right.kind in ("money", "rate"):
        return PLAIN
    return _union((left, right))


NOT_CHECKED = (exp.Count, exp.GroupConcat, exp.ArrayAgg, exp.LogicalAnd, exp.LogicalOr)
CONDITIONS = (
    exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.And, exp.Or, exp.Not,
    exp.Is, exp.In, exp.Like, exp.ILike, exp.Between, exp.Exists, exp.Boolean, exp.Predicate,
)  # fmt: skip


def _lookup(context: Context | None, column: exp.Column) -> Value:
    name, source = column.name.lower(), column.table.lower()
    while context is not None:
        found = []
        for world in context.worlds:
            rows = [world[source]] if source in world else [] if source else world.values()
            found += [row[name] for row in rows if name in row][:1]
        if found:
            return _union(found)
        context = context.outer
    return PLAIN


def _children(node: exp.Expression) -> Iterator[exp.Expression]:
    return (child for child in node.iter_expressions() if isinstance(child, exp.Expression))


def _value(node: exp.Expression, context: Context) -> Value:
    if isinstance(node, exp.Column):
        return _lookup(context, node)
    if isinstance(node, exp.Literal):
        return _text(node.name) if node.is_string else PLAIN
    if isinstance(node, exp.Null):
        return NULL
    if isinstance(node, (exp.Alias, exp.Paren, exp.Cast, exp.Neg, exp.Trim, exp.Nullif)):  # Cast covers TryCast
        if isinstance(node, exp.Nullif):
            _value(node.expression, context)
        return _value(node.this, context)
    if isinstance(node, (exp.Upper, exp.Lower)):
        value = _value(node.this, context)
        if value.kind != "text":
            return value
        return _text(value.text.upper() if isinstance(node, exp.Upper) else value.text.lower())
    if isinstance(node, (exp.Select, exp.SetOperation, exp.Subquery)):
        relation = _relation(node, context, context.ctes)
        first = relation.columns[0] if relation.columns else ""
        return _union(row.get(first, PLAIN) for row in relation.rows)
    if isinstance(node, exp.Case):
        return _case(node, context)
    if isinstance(node, exp.Coalesce):
        seen = []
        for part in (node.this, *node.expressions):
            value = _value(part, context)
            if value != NULL:
                seen.append(value)
            if value.kind in ("money", "rate", "text"):
                break
        return _union(seen)
    if isinstance(node, exp.Window):
        return _window(node, context)
    if isinstance(node, (exp.Filter, exp.AggFunc, exp.WithinGroup)):
        return _aggregate(node, [context])
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        return _arithmetic(node, _value(node.this, context), _value(node.expression, context))
    if isinstance(node, CONDITIONS):
        _condition(node, context)
        return PLAIN
    value = _union(_value(child, context) for child in _children(node))
    if isinstance(node, (exp.Concat, exp.ConcatWs, exp.DPipe, exp.TimeToStr)) or value.kind in ("text", "key"):
        return PLAIN
    if isinstance(node, (exp.Greatest, exp.Least)):
        return _one_unit(value, node)
    return value


def _case(node: exp.Case, context: Context) -> Value:
    values = []
    for branch in node.args.get("ifs") or []:
        if node.this is not None:
            matches = _equal(_value(node.this, context), _value(branch.this, context))
        else:
            matches = _condition(branch.this, context)
        value = _value(branch.args["true"], context)
        if matches is not False:
            values.append(value)
        if matches is True:
            return _union(values)
    default = node.args.get("default")
    return _union([*values, _value(default, context) if default is not None else NULL])


def _aggregate(node: exp.Expression, contexts: list[Context]) -> Value:
    """An aggregate over every world of these contexts."""
    call, condition = node, None
    if isinstance(call, exp.Filter):
        condition, call = call.expression.this, call.this
    if isinstance(call, exp.WithinGroup):  # percentile_cont(0.5) within group (order by amount)
        arguments = [ordered.this for ordered in call.expression.expressions]
    else:
        arguments = [part for part in _children(call) if not isinstance(part, exp.Order)]
    # The argument of a window over groups is itself an aggregate: it has one value per group, not per world.
    nested = any(_has_aggregate(argument) for argument in arguments)
    values = []
    for context in contexts:
        for one in [context] if nested else [context.on([world]) for world in context.worlds]:
            if condition is not None and _condition(condition, one) is False:
                continue
            values += [_value(argument, one) for argument in arguments]
    if isinstance(call, NOT_CHECKED):
        return PLAIN
    value = _one_unit(_union(values), node)
    return _money(*value.units, total=True) if value.kind == "money" else value


def _window(node: exp.Window, context: Context) -> Value:
    named = context.windows.get((node.args.get("alias") and node.alias or node.name or "").lower())
    partition = node.args.get("partition_by") or (named.args.get("partition_by") if named else None) or []
    order = node.args.get("order") or (named.args.get("order") if named else None)
    mine = _label(partition, context)
    rows = [peer for peer in context.peers or [context] if _label(partition, peer) == mine]
    if order is not None:
        _check_ranking([ordered.this for ordered in order.expressions], rows, _value, node)
    if isinstance(node.this, (exp.Filter, exp.AggFunc, exp.WithinGroup)):
        return _aggregate(node.this, rows)
    return _value(node.this, context)


def _label(parts: Iterable[exp.Expression], context: Context) -> tuple[str, ...]:
    """What tells the currencies apart among these expressions: the ones that are a known text in this world."""
    values = [_value(part, context) for part in parts]
    return tuple(value.text if value.kind == "text" else "" for value in values)


def _check_ranking(
    keys: list[Any], rows: list[Any], evaluate: Callable[[Any, Any], Value], node: exp.Expression
) -> None:
    """Refuse an order that compares amounts in different currencies (after the keys that are the currency itself)."""
    for key in keys:
        values = [evaluate(key, row) for row in rows]
        value = _union(values)
        if value.kind == "money":
            if len(value.units) > 1:
                shown = node.sql(dialect="postgres")[-120:]
                raise MixedCurrencies(f"El orden de «{shown}» compara COP con USD. {RANKING_FIX}")
            return
        if not all(item.kind == "text" for item in values):
            return


# ---- conditions: True, False, or None when it depends on more than the currency -----------------------------------


def _equal(left: Value, right: Value) -> bool | None:
    if NULL in (left, right):
        return False
    if left.kind == right.kind == "text":
        return left.text == right.text
    if left.kind == right.kind == "key" and left.text.split(":")[0] == right.text.split(":")[0]:
        return None if left == right else False  # an account has one currency
    return None


def _condition(node: exp.Expression, context: Context) -> bool | None:
    if isinstance(node, exp.Paren):
        return _condition(node.this, context)
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Not):
        result = _condition(node.this, context)
        return None if result is None else not result
    if isinstance(node, (exp.And, exp.Or)):
        results = (_condition(node.this, context), _condition(node.expression, context))
        decisive = isinstance(node, exp.Or)
        if decisive in results:
            return decisive
        return None if None in results else not decisive
    if isinstance(node, exp.Exists):
        return None if _relation(node.this, context, context.ctes).rows else False
    if isinstance(node, exp.In):
        value = _value(node.this, context)
        options = [_value(option, context) for option in node.expressions]
        query = node.args.get("query")
        if query is not None:
            relation = _relation(query, context, context.ctes)
            options = [row.get(relation.columns[0], PLAIN) for row in relation.rows]
        results = [_equal(value, option) for option in options]
        if True in results:
            return True if query is None else None
        return None if None in results else False
    if isinstance(node, exp.Is):
        value = _value(node.this, context)
        return True if value == NULL and isinstance(node.expression, exp.Null) else None
    if isinstance(node, (exp.EQ, exp.NullSafeEQ)):
        return _equal(_value(node.this, context), _value(node.expression, context))
    if isinstance(node, (exp.NEQ, exp.NullSafeNEQ)):
        result = _equal(_value(node.this, context), _value(node.expression, context))
        return None if result is None else not result
    if isinstance(node, (exp.Like, exp.ILike)):
        value, pattern = _value(node.this, context), _value(node.expression, context)
        if value.kind != "text" or pattern.kind != "text":
            return None
        texts = (value.text, pattern.text.replace("%", "*").replace("_", "?"))
        if isinstance(node, exp.ILike):
            texts = (texts[0].lower(), texts[1].lower())
        return fnmatchcase(*texts)
    for child in _children(node):  # nothing is known, but what is inside still has to be checked
        _value(child, context)
    return None


# ---- queries ----------------------------------------------------------------------------------------------------


def _distinct(rows: Iterable[Row]) -> tuple[Row, ...]:
    return tuple({tuple(row.items()): row for row in rows}.values())


def _has_aggregate(node: exp.Expression, *, windowed: bool = False) -> bool:
    """Whether the expression itself aggregates: not in a subquery, and not only as a window function."""
    if isinstance(node, exp.Query):
        return False
    if isinstance(node, exp.Window):
        call = node.this.this if isinstance(node.this, exp.Filter) else node.this
        others = [child for child in _children(node) if child is not node.this]
        return _has_aggregate(call, windowed=True) or any(_has_aggregate(child) for child in others)
    if isinstance(node, exp.AggFunc) and not windowed:
        return True
    return any(_has_aggregate(child) for child in _children(node))


def _source(node: exp.Expression, context: Context) -> tuple[str, Relation]:
    if isinstance(node, exp.Lateral):
        alias, relation = node.alias, _source(node.this, context)[1]
    elif isinstance(node, exp.Table):
        name = node.name.lower()
        relation = None if node.db else context.ctes.get(name)
        relation = relation or VIEWS.get(name) or Relation((), ({},))
        alias = node.alias_or_name
    elif isinstance(node, exp.Query):
        alias, relation = node.alias, _relation(node, context.outer, context.ctes)
    else:
        alias, relation = node.alias_or_name, Relation((), ({},))
    renamed = [column.name.lower() for column in node.args["alias"].columns] if node.args.get("alias") else []
    if renamed:
        names = dict(zip(relation.columns, renamed, strict=False))
        relation = Relation(
            tuple(names.get(column, column) for column in relation.columns),
            tuple({names.get(column, column): value for column, value in row.items()} for row in relation.rows),
        )
    return alias.lower() or f"?{id(node)}", relation


def _join(worlds: list[World], join: exp.Join, context: Context) -> list[World]:
    side = (join.side or "").upper()
    lateral = isinstance(join.this, exp.Lateral)
    # A lateral subquery reads the row it is joined to, so it is worked out again for each one.
    alias, relation = ("", Relation((), ())) if lateral else _source(join.this, context)
    condition, using = join.args.get("on"), [column.name.lower() for column in join.args.get("using") or []]
    result, matched = [], set()
    for world in worlds:
        if lateral:
            alias, relation = _source(join.this, Context([], context.on([world]), [], context.ctes))
        found = False
        for index, row in enumerate(relation.rows):
            shared = using
            if (join.method or "").upper() == "NATURAL":
                shared = [name for name in row if any(name in other for other in world.values())]
            same = [_equal(row.get(name, PLAIN), _lookup(context.on([world]), exp.column(name))) for name in shared]
            joined = {**world, alias: row}
            if False in same or (condition is not None and _condition(condition, context.on([joined])) is False):
                continue
            found = True
            matched.add(index)
            result.append(joined)
        if not found and side in ("LEFT", "FULL"):
            result.append({**world, alias: dict.fromkeys(relation.columns, NULL)})
        if len(result) > MAX_WORLDS:
            raise MixedCurrencies("La consulta une demasiadas tablas. Escribe una más simple.")
    if side in ("RIGHT", "FULL") and worlds:
        empty = {name: dict.fromkeys(row, NULL) for name, row in worlds[0].items()}
        result += [{**empty, alias: row} for index, row in enumerate(relation.rows) if index not in matched]
    return result


def _limit(node: exp.Expression) -> int | None:
    """The rows the statement keeps; None when it keeps all that could ever be shown."""
    limit = node.args.get("limit")
    if limit is None:
        return None
    count = limit.args.get("count") if isinstance(limit, exp.Fetch) else limit.expression
    try:
        kept = int(count.name)
    except (AttributeError, ValueError):
        return 1
    return None if kept >= MAX_ROWS else kept


def _ordinal(node: exp.Expression) -> int | None:
    return int(node.name) - 1 if isinstance(node, exp.Literal) and not node.is_string and node.name.isdigit() else None


def _projections(select: exp.Select, relations: dict[str, Relation]) -> list[tuple[str, exp.Expression]]:
    """The output columns, with the stars spelled out."""
    result: list[tuple[str, exp.Expression]] = []
    for index, node in enumerate(select.expressions):
        if node.is_star and isinstance(node, (exp.Star, exp.Column)):
            wanted = node.table.lower() if isinstance(node, exp.Column) else ""
            for alias, relation in relations.items():
                if not wanted or wanted == alias:
                    result += [(name, exp.column(name, table=alias)) for name in relation.columns]
        else:
            result.append((node.alias_or_name.lower() or f"?{index}", node))
    return result


def _with(node: exp.Expression, outer: Context | None, ctes: dict[str, Relation]) -> dict[str, Relation]:
    clause = node.args.get("with_") or node.args.get("with")
    if clause is None:
        return ctes
    ctes = dict(ctes)
    for cte in clause.expressions:
        name = cte.alias.lower()
        renamed = [column.name.lower() for column in cte.args["alias"].columns]
        for _ in range(2 if clause.args.get("recursive") else 1):  # the second time it reads what it gave the first
            relation = _relation(cte.this, outer, ctes)
            names = dict(zip(relation.columns, renamed, strict=False))
            ctes[name] = Relation(
                tuple(names.get(column, column) for column in relation.columns),
                tuple({names.get(column, column): value for column, value in row.items()} for row in relation.rows),
            )
    return ctes


def _relation(node: exp.Expression, outer: Context | None, ctes: dict[str, Relation]) -> Relation:
    ctes = _with(node, outer, ctes)
    if isinstance(node, exp.Select):
        return _select(node, outer, ctes)
    if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Query) and not node.args.get("joins"):
        relation = _relation(node.this, outer, ctes)
    elif isinstance(node, exp.SetOperation):
        left, right = _relation(node.this, outer, ctes), _relation(node.expression, outer, ctes)
        moved = (
            {name: row.get(other, PLAIN) for name, other in zip(left.columns, right.columns, strict=False)}
            for row in right.rows
        )
        relation = Relation(left.columns, _distinct([*left.rows, *moved]))
    else:
        raise MixedCurrencies("No se puede comprobar la moneda de esa forma de consulta. Escribe una más simple.")

    order = node.args.get("order")
    if order is not None and _limit(node) is not None:

        def evaluate(key: exp.Expression, row: Row) -> Value:
            position = _ordinal(key)
            if position is not None and position < len(relation.columns):
                return row.get(relation.columns[position], PLAIN)
            return _value(key, Context([{"": row}], outer, [], ctes))

        _check_ranking([ordered.this for ordered in order.expressions], list(relation.rows), evaluate, order)
    return relation


def _select(select: exp.Select, outer: Context | None, ctes: dict[str, Relation]) -> Relation:
    windows = {window.name.lower(): window for window in select.args.get("windows") or []}
    base = Context([{}], outer, [], ctes, windows)
    relations: dict[str, Relation] = {}
    source = select.args.get("from_") or select.args.get("from")
    if source is not None:
        alias, first = _source(source.this, base)
        relations[alias] = first
        base.worlds = [{alias: row} for row in first.rows]
        for join in [*(source.this.args.get("joins") or []), *(select.args.get("joins") or [])]:
            if not isinstance(join.this, exp.Lateral):
                alias, joined = _source(join.this, base)
                relations[alias] = joined
            base.worlds = _join(base.worlds, join, base)
        for lateral in select.args.get("laterals") or []:
            base.worlds = _join(base.worlds, exp.Join(this=lateral.copy()), base)

    where = select.args.get("where")
    if where is not None:
        base.worlds = [world for world in base.worlds if _condition(where.this, base.on([world])) is not False]

    output = _projections(select, relations)
    by_name = dict(reversed(output))  # the first column of a name wins
    group, having = select.args.get("group"), select.args.get("having")
    order = [ordered.this for ordered in select.args["order"].expressions] if select.args.get("order") else []

    def from_output(node: exp.Expression) -> exp.Expression | None:
        position = _ordinal(node)
        if position is not None:
            return output[position][1] if position < len(output) else None
        return by_name.get(node.name.lower()) if isinstance(node, exp.Column) and not node.table else None

    if group is not None or having is not None or any(_has_aggregate(node) for node in [*select.expressions, *order]):
        # GROUP BY reads a bare name as a column of the sources first, and as an output column otherwise. The keys of
        # ROLLUP and CUBE are left out: they also give rows with everything together.
        known = {name for world in base.worlds for row in world.values() for name in row}
        keys = []
        for node in group.expressions if group is not None else []:
            if not (isinstance(node, exp.Column) and node.name.lower() in known):
                node = from_output(node) or node
            keys.append(node)
        groups: dict[tuple[str, ...], list[World]] = {} if group is not None else {(): []}
        for world in base.worlds:
            groups.setdefault(_label(keys, base.on([world])), []).append(world)
        rows = [base.on(worlds) for worlds in groups.values()]
        if having is not None:
            rows = [row for row in rows if _condition(having.this, row) is not False]
    else:
        rows = [base.on([world]) for world in base.worlds]
    for row in rows:
        row.peers = rows

    result = [{name: _value(node, row) for name, node in reversed(output)} for row in rows]
    keys = [from_output(node) or node for node in order]
    _check_cut(select, keys, rows, from_output)
    return Relation(tuple(dict.fromkeys(name for name, _ in output)), _distinct(result))


def _check_cut(
    select: exp.Select,
    keys: list[exp.Expression],
    rows: list[Context],
    from_output: Callable[[exp.Expression], exp.Expression | None],
) -> None:
    """Refuse to keep only the first rows of an order that compares both currencies."""
    limit, distinct = _limit(select), select.args.get("distinct")
    on = distinct.args.get("on") if distinct is not None else None
    if on is None:
        if limit is not None and keys:
            _check_ranking(keys, rows, _value, select.args["order"])
        return
    firsts = [from_output(node) or node for node in (on.expressions if isinstance(on, exp.Tuple) else [on])]
    parts: dict[tuple[str, ...], list[Context]] = {}
    for row in rows:
        parts.setdefault(_label(firsts, row), []).append(row)
    for part in parts.values():
        _check_ranking(keys[len(firsts) :], part, _value, select.args.get("order") or select)
    if limit is not None and limit < len(parts):
        raise MixedCurrencies(f"El LIMIT deja fuera una moneda. {RANKING_FIX}")


def _check_labels(relation: Relation) -> None:
    """Totals in both currencies need something in their row that says which is which."""
    for column in relation.columns:
        units: dict[tuple[str, ...], frozenset[str]] = {}
        for row in relation.rows:
            value = row[column]
            if value.kind == "money" and value.total:
                label = tuple(other.text for other in row.values() if other.kind == "text")
                units[label] = units.get(label, frozenset()) | value.units
        if any(len(found) > 1 for found in units.values()):
            raise MixedCurrencies(f"La columna {column} trae totales en COP y en USD sin distinguirlos. {LABEL_FIX}")


def check(tree: exp.Expression) -> None:
    """Refuse the statement (already accepted by `assistant_sql.check`) if one of its figures mixes currencies."""
    _check_labels(_relation(tree, None, {}))
