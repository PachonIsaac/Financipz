"""Refusing the SQL of the language model when a figure would mix pesos and dollars, or not say which one it is.

Accounts are in COP or USD, and the views give each amount in the currency of its account. A total, a ranking or a
comparison over both is a wrong number that looks right, so it is stopped here and not only in the prompt.

How: the statement is evaluated over the *currencies* of its rows instead of over the rows. Each view is stood for by
one "world" per currency that a row of it can have, and every expression has a value in each world: money in a unit, a
constant text, an exchange rate... Filters, joins and CASE drop the worlds they contradict and GROUP BY separates them.
What is refused is then a short list:
* one figure, comparison or order over money in more than one unit;
* a conversion written by hand: `amount_cop` and `balance_cop` already have it, and a join with the rates loses the days
  that have none. Only crypto, which is always in dollars, may be multiplied by a rate;
* a sum of `amount_cop` that does not count the dollars that had no rate, or an order that hides them at the end;
* money in the result whose row does not say its currency, in another column or in the name of the column.

Budgets have no currency anywhere in the model: they are taken to be in COP, the base currency. Accounts are matched by
name, as the views only give the name; grouping by account is not grouping by currency.
"""

import re
from collections.abc import Callable, Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from fnmatch import fnmatchcase

from sqlglot import expressions as exp

CURRENCIES = ("COP", "USD")
MAX_STEPS = 40_000  # what the evaluation may cost: a real query takes hundreds, and this is a fraction of a second
MANY_ROWS = 60  # a LIMIT from here on is not a ranking: it is all that the answer can show
# Columns with so few values that both currencies still fit in the result, and that do not settle an order.
FEW_VALUES = frozenset({"category", "parent_category", "account", "target_account", "type", "classification", "source"})
# What a text or the name of a column can say, and the columns of the views whose unit is known without saying it.
UNIT_NAMES = {
    "COP": frozenset({"cop", "peso", "pesos"}),
    "USD": frozenset({"usd", "usdt", "dolar", "dolares", "dólar", "dólares"}),
}
FIXED_UNITS = {"limit_amount": "COP", "price": "USD"}

IN_PESOS = (
    "Si piden un total en pesos: SUM(amount_cop) AS total_cop, COUNT(amount) FILTER (WHERE amount_cop IS NULL) AS "
    "sin_trm (en accounts, solo SUM(balance_cop) AS total_cop)."
)
GROUP_FIX = f"Pon currency en el SELECT y en el GROUP BY para dar una fila por moneda. {IN_PESOS}"
RANKING_FIX = (
    "Da el primero de cada moneda: SELECT DISTINCT ON (currency) currency, ... ORDER BY currency, <monto> DESC, sin "
    "LIMIT (si sumas, con GROUP BY currency, ...). Para varios por moneda: SELECT * FROM (SELECT ..., currency, "
    "ROW_NUMBER() OVER (PARTITION BY currency ORDER BY <monto> DESC) AS n FROM ...) x WHERE n <= 5 ORDER BY currency, n"
)
BUDGET_FIX = (
    "El presupuesto (limit_amount) está en COP: compáralo con SUM(t.amount_cop) AS gastado_cop, y agrega "
    "COUNT(t.amount) FILTER (WHERE t.amount_cop IS NULL) AS sin_trm. No agrupes por currency."
)
CONVERSION_FIX = (
    "No conviertas a mano ni unas fx_rates: usa la columna amount_cop de transactions o balance_cop de accounts, que "
    f"ya están en pesos. {IN_PESOS} Los sobres no se convierten: agrupa por currency."
)
COMPARE_FIX = "Compara solo montos de la misma moneda (a.currency = b.currency), o usa amount_cop en los dos lados."
MISSING_FIX = (
    "amount_cop es NULL en los USD sin TRM: agrega COUNT(amount) FILTER (WHERE amount_cop IS NULL) AS sin_trm al "
    "SELECT."
)
NULLS_FIX = "amount_cop es NULL en los USD sin TRM, que quedarían al final: ordena por amount_cop DESC NULLS FIRST."
LABEL_FIX = (
    "Incluye en el SELECT la columna currency (target_currency para target_amount), o nombra la columna con su moneda "
    "real, por ejemplo total_cop o total_usd."
)
SIMPLER_FIX = "La consulta es demasiado compleja para comprobar sus monedas. Escribe una más simple."


class MixedCurrencies(ValueError):
    """A figure of the statement mixes currencies or hides its own. The message tells the model what to do."""


@dataclass(frozen=True)
class Value:
    """What is known of an expression in one world. `kind`: null, plain, text, key, money or rate."""

    kind: str
    text: str = ""  # text: the constant. key: which entity and currency it belongs to.
    units: frozenset[str] = frozenset()  # money: the currencies it may be in
    tags: frozenset[str] = frozenset()  # money: account, budget or crypto; and partial if it is null without a rate


NULL = Value("null")
PLAIN = Value("plain")
RATE = Value("rate")


def _text(value: str) -> Value:
    return Value("text", value)


def _key(entity: str, currency: str) -> Value:
    return Value("key", f"{entity}:{currency}")


def _money(unit: str, *tags: str) -> Value:
    return Value("money", units=frozenset({unit}), tags=frozenset(tags or {"account"}))


Row = dict[str, Value]  # one row of a relation in one world; a column that is not there is plain


@dataclass(frozen=True)
class Relation:
    columns: tuple[str, ...]
    rows: tuple[Row, ...]
    exact: bool = False  # nothing but currencies decided which rows are in it


def _views() -> dict[str, Relation]:
    def relation(rows: Iterable[Row], *others: str) -> Relation:
        rows = tuple({**dict.fromkeys(others, PLAIN), **row} for row in rows)
        return Relation(tuple(rows[0]), rows, exact=True)

    def transaction(source: str, target: str) -> Row:
        crossed = source != target  # only then are the amount received and its rate stored
        return {
            "currency": _text(source),
            "amount": _money(source),
            "account": _key("account", source),
            "target_account": _key("account", target),
            "target_amount": _money(target) if crossed else NULL,
            "fx_rate": RATE if crossed else NULL,
            "trm": RATE,
            "amount_cop": _money("COP", "account", "partial") if source == "USD" else _money("COP"),
            "target_currency": _text(target),
        }

    def account(c: str) -> Row:
        return {"name": _key("account", c), "currency": _text(c), "balance": _money(c), "balance_cop": _money("COP")}

    def envelope(c: str) -> Row:
        money = {"held": _money(c), "target_amount": _money(c)}
        return {"name": _key("envelope", c), "account": _key("account", c), **money, "currency": _text(c)}

    def entry(c: str) -> Row:
        return {"envelope": _key("envelope", c), "amount": _money(c), "currency": _text(c)}

    dollars, pesos = _money("USD", "crypto"), _money("COP", "crypto")
    trade = {"price": dollars, "total_usdt": dollars, "total_cop": pesos, "trm": RATE}
    return {
        "accounts": relation(map(account, CURRENCIES), "type", "counterparty", "archived", "include_in_balance"),
        "categories": relation([{"name": PLAIN}], "parent", "type"),
        "transactions": relation(
            (transaction(source, target) for source in CURRENCIES for target in CURRENCIES),
            "day", "type", "category", "parent_category", "merchant", "note", "classification", "source",
        ),
        "budgets": relation([{"limit_amount": _money("COP", "budget")}], "category", "month"),
        "envelopes": relation(map(envelope, CURRENCIES), "due_date", "repeats_yearly", "archived"),
        "envelope_entries": relation(map(entry, CURRENCIES), "day", "note"),
        # Pesos per dollar: the table only accepts USD.
        "fx_rates": relation([{"currency": _text("USD"), "value": RATE}], "day", "source"),
        "crypto_balances": relation([{"value_usd": dollars}], "day", "account", "asset", "quantity"),
        "crypto_trades": relation([trade], "day", "account", "pair", "side", "quantity", "fee", "fee_asset"),
    }  # fmt: skip


VIEWS = _views()
ACCOUNT_VIEWS = frozenset({"accounts", "transactions", "envelopes", "envelope_entries", "budgets"})

World = dict[str, Row]  # the row that each source of a SELECT has in one world


@dataclass
class Context:
    """Where an expression is evaluated: one world, or the worlds of one group."""

    worlds: list[World]
    outer: "Context | None" = None
    peers: list["Context"] = field(default_factory=list)  # the other rows a window function sees
    ctes: dict[str, Relation] = field(default_factory=dict)

    def on(self, worlds: list[World]) -> "Context":
        return Context(worlds, self.outer, [], self.ctes)


_steps: ContextVar[list[int]] = ContextVar("steps")


def _spend(steps: int) -> None:
    left = _steps.get()
    left[0] -= steps
    if left[0] < 0:
        raise MixedCurrencies(SIMPLER_FIX)


# ---- values -------------------------------------------------------------------------------------------------


def _union(values: Iterable[Value]) -> Value:
    """The value of something that may be any of these."""
    found = {value for value in values if value != NULL}
    if not found:
        return NULL
    money = [value for value in found if value.kind == "money"]
    if money:
        units, tags = (frozenset().union(*(getattr(value, name) for value in money)) for name in ("units", "tags"))
        return Value("money", units=units, tags=tags)
    if len(found) == 1:
        return found.pop()
    return RATE if RATE in found else PLAIN


def _refuse(problem: str, fix: str) -> MixedCurrencies:
    return MixedCurrencies(f"{problem}. {fix}")


def _shown(node: exp.Expression) -> str:
    return node.sql(dialect="postgres")[:120]


def _tables(select: exp.Select) -> set[str]:
    """The tables that a SELECT reads itself, not in a subquery."""
    source = select.args.get("from_")
    return {node.this.name.lower() for node in [source, *(select.args.get("joins") or [])] if node is not None}


def _one_unit(value: Value, node: exp.Expression, fix: str = "") -> Value:
    """Refuse the money that may be in more than one currency."""
    if len(value.units) > 1:
        select = node.parent_select
        ranked = select is not None and select.args.get("order") and select.args.get("limit")
        budget = "budget" in value.tags or select is not None and "budgets" in _tables(select)
        fix = BUDGET_FIX if budget else fix or (RANKING_FIX if ranked else GROUP_FIX)
        raise _refuse(f"{_shown(node)} mezcla COP y USD", fix)
    return value


def _arithmetic(node: exp.Binary, left: Value, right: Value) -> Value:
    if NULL in (left, right):
        return NULL
    kinds = {left.kind, right.kind}
    both = _union((left, right))
    if isinstance(node, (exp.Add, exp.Sub)):
        return _one_unit(both, node)
    if kinds == {"money"}:
        if both.tags == {"crypto"} and left.units != right.units:  # pesos per dollar
            return RATE
        _one_unit(both, node)
        return PLAIN
    if kinds == {"money", "rate"}:
        money = left if left.kind == "money" else right
        source, result = ("USD", "COP") if isinstance(node, exp.Mul) else ("COP", "USD")
        if money.tags != {"crypto"} or money.units != {source} or (right is money and isinstance(node, exp.Div)):
            raise _refuse(f"{_shown(node)} convierte a mano con una tasa", CONVERSION_FIX)
        return _money(result, "crypto")
    return PLAIN if isinstance(node, exp.Div) and right.kind == "money" else both


NOT_CHECKED = (exp.Count, exp.LogicalAnd, exp.LogicalOr)
COMPARISONS = (exp.EQ, exp.NEQ, exp.NullSafeEQ, exp.NullSafeNEQ, exp.GT, exp.GTE, exp.LT, exp.LTE)
CONDITIONS = (*COMPARISONS, exp.And, exp.Or, exp.Not, exp.Is, exp.Boolean, exp.Predicate)


def _lookup(context: Context | None, column: exp.Column) -> Value:
    name, source = column.name.lower(), column.table.lower()
    while context is not None:
        _spend(len(context.worlds))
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
    _spend(1)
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
            seen.append(_value(part, context))
            if isinstance(part, exp.Column) and part.name.lower() == "target_amount" and seen[-1] != NULL:
                break  # it is always there when the currencies differ
        if RATE in seen and any(value.kind in ("plain", "text") for value in seen):
            raise _refuse(f"{_shown(node)} inventa la tasa que falta", CONVERSION_FIX)
        return _one_unit(_union(seen), node)
    if isinstance(node, exp.Window):
        return _window(node, context)
    if isinstance(node, (exp.Filter, exp.AggFunc, exp.WithinGroup)):
        return _aggregate(node, [context])
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        return _arithmetic(node, _value(node.this, context), _value(node.expression, context))
    if isinstance(node, CONDITIONS):
        _condition(node, context)
        return PLAIN
    values = [_value(child, context) for child in _children(node)]
    value = _union(values)
    if isinstance(node, (exp.Concat, exp.ConcatWs, exp.DPipe)):
        labels = {_unit_named(part.text) for part in values if part.kind == "text"}
        return value if value.kind == "money" and not value.units <= labels else PLAIN
    if value.kind in ("text", "key"):
        return PLAIN
    return _one_unit(value, node)  # greatest, least, to_char, round...


def _case(node: exp.Case, context: Context) -> Value:
    values = []
    for branch in node.args.get("ifs") or []:
        if node.this is not None:
            matches = _equal(_value(node.this, context), _value(branch.this, context))
        else:
            matches = _condition(branch.this, context)
        if matches is not False:
            values.append(_value(branch.args["true"], context))
        if matches is True:
            break
    else:
        default = node.args.get("default")
        values.append(_value(default, context) if default is not None else NULL)
    return _one_unit(_union(values), node)


def _aggregate(node: exp.Expression, contexts: list[Context]) -> Value:
    """An aggregate over every world of these contexts."""
    call, condition = node, None
    if isinstance(call, exp.Filter):
        condition, call = call.expression.this, call.this
    if isinstance(call, exp.WithinGroup):  # percentile_cont(0.5) within group (order by amount)
        arguments = [ordered.this for ordered in call.expression.expressions]
    else:
        arguments = [part.this if isinstance(part, exp.Order) else part for part in _children(call)]
        arguments = [part for part in arguments if isinstance(part, exp.Expression)]
    # The argument of a window over groups is itself an aggregate: it has one value per group, not per world.
    nested = any(_has_aggregate(argument) for argument in arguments)
    ones = [
        one
        for context in contexts
        for one in ([context] if nested else [context.on([world]) for world in context.worlds])
        if condition is None or _condition(condition, one) is not False
    ]
    order = call.find(exp.Order) if isinstance(call, exp.AggFunc) else None  # array_agg(merchant ORDER BY amount)
    if order is not None and order.parent_select is call.parent_select:
        _check_order(_order_keys(order), ones)
    values = [_value(argument, one) for one in ones for argument in arguments]
    if isinstance(call, NOT_CHECKED):
        return PLAIN
    value = _one_unit(_union(values), node)
    if "partial" in value.tags:
        if not _counts_missing(node.root()):
            raise _refuse(f"{_shown(node)} deja por fuera montos sin decirlo", MISSING_FIX)
        return Value("money", units=value.units, tags=value.tags - {"partial"})
    return value


def _counts_missing(tree: exp.Expression) -> bool:
    """Whether some column of the statement tells the amounts without a rate apart."""
    return any(
        isinstance(test.this, exp.Column)
        and test.this.name.lower() in ("amount_cop", "trm")
        and isinstance(test.expression, exp.Null)
        and test.find_ancestor(exp.Filter, exp.Case) is not None
        for test in tree.find_all(exp.Is)
    )


def _window(node: exp.Window, context: Context) -> Value:
    if node.args.get("alias"):  # defined in a WINDOW clause
        raise MixedCurrencies(SIMPLER_FIX)
    partition, order = node.args.get("partition_by") or [], node.args.get("order")
    mine = _label(partition, context)
    rows = [peer for peer in context.peers or [context] if _label(partition, peer) == mine]
    if order is not None:
        _check_order(_order_keys(order), rows)
    if isinstance(node.this, (exp.Filter, exp.AggFunc, exp.WithinGroup)):
        return _aggregate(node.this, rows)
    return _value(node.this, context)


def _label(parts: Iterable[exp.Expression], context: Context) -> tuple[str, ...]:
    """What tells the currencies apart among these expressions: the ones that are a known text in this world."""
    values = [_value(part, context) for part in parts]
    return tuple(value.text if value.kind == "text" else "" for value in values)


Resolver = Callable[[exp.Expression], exp.Expression | None]  # from the position or name of a column to what it is
Key = tuple[exp.Expression, bool]  # an expression to order by, and whether its nulls come first


def _order_keys(node: exp.Expression, resolve: Resolver = lambda _: None) -> list[Key]:
    order = node if isinstance(node, exp.Order) else node.args.get("order")
    ordered = order.expressions if order is not None else []
    return [(resolve(key.this) or key.this, bool(key.args.get("nulls_first"))) for key in ordered]


def _check_order(keys: list[Key], rows: list[Context]) -> None:
    """Refuse an order that compares amounts in different currencies, up to the first key that settles it by itself."""
    for key, nulls_first in keys:
        value = _union(values := [_value(key, row) for row in rows])
        if value.kind == "money":
            if "partial" in value.tags and not nulls_first:
                raise _refuse(f"El orden por {_shown(key)} esconde montos", NULLS_FIX)
            _one_unit(value, key, RANKING_FIX)
            return
        few = isinstance(key, exp.Column) and key.name.lower() in FEW_VALUES
        if not few and any(item.kind != "text" for item in values):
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


def _operands(node: exp.Expression, context: Context) -> tuple[Value, Value]:
    """The two sides of a comparison, which cannot be money in different currencies."""
    sides = [node.this, node.expression]
    if isinstance(sides[1], (exp.All, exp.Any)):
        sides[1] = sides[1].this
    left, right = (_value(side, context) for side in sides)
    if left.kind == right.kind == "money":
        _one_unit(_union((left, right)), node, COMPARE_FIX)
    return left, right


def _junction(node: exp.And | exp.Or, context: Context) -> bool | None:
    """What one side settles makes the other one irrelevant, in whatever order they are written."""
    decisive = isinstance(node, exp.Or)
    results, refusal = [], None
    for side in (node.this, node.expression):
        try:
            results.append(_condition(side, context))
        except MixedCurrencies as error:
            refusal = refusal or error
    if decisive in results:
        return decisive
    if refusal is not None:
        raise refusal
    return None if None in results else not decisive


def _condition(node: exp.Expression, context: Context) -> bool | None:
    _spend(1)
    if isinstance(node, exp.Paren):
        return _condition(node.this, context)
    if isinstance(node, exp.Boolean):
        return bool(node.this)
    if isinstance(node, exp.Not):
        result = _condition(node.this, context)
        return None if result is None else not result
    if isinstance(node, (exp.And, exp.Or)):
        return _junction(node, context)
    if isinstance(node, exp.Exists):
        return None if _relation(node.this, context, context.ctes).rows else False
    if isinstance(node, exp.In):
        value = _value(node.this, context)
        options = [_value(option, context) for option in node.expressions]
        query = node.args.get("query")
        if query is not None:
            relation = _relation(query, context, context.ctes)
            options = [row.get(relation.columns[0], PLAIN) for row in relation.rows]
            if relation.exact and value.kind == "key" and value in options:  # all the accounts of a currency
                return True
        if value.kind == "money":
            _one_unit(_union((value, *(option for option in options if option.kind == "money"))), node, COMPARE_FIX)
        results = [_equal(value, option) for option in options]
        if True in results:
            return True if query is None else None
        return None if None in results else False
    if isinstance(node, exp.Is):
        value = _value(node.this, context)
        if not isinstance(node.expression, exp.Null):
            return None
        if isinstance(node.this, exp.Column) and node.this.name.lower() == "amount_cop" and value.kind == "money":
            return None if "partial" in value.tags else False  # pesos always have their amount in pesos
        return True if value == NULL else None
    if isinstance(node, (exp.EQ, exp.NullSafeEQ)):
        return _equal(*_operands(node, context))
    if isinstance(node, (exp.NEQ, exp.NullSafeNEQ)):
        result = _equal(*_operands(node, context))
        return None if result is None else not result
    if isinstance(node, (exp.Like, exp.ILike)):
        value, pattern = _value(node.this, context), _value(node.expression, context)
        if value.kind != "text" or pattern.kind != "text":
            return None
        texts = (value.text, pattern.text.replace("%", "*").replace("_", "?"))
        if isinstance(node, exp.ILike):
            texts = (texts[0].lower(), texts[1].lower())
        return fnmatchcase(*texts)
    if isinstance(node, COMPARISONS):
        _operands(node, context)
        return None
    for child in _children(node):  # nothing is known, but what is inside still has to be checked
        _value(child, context)
    return None


# ---- queries ----------------------------------------------------------------------------------------------------


def _renamed(relation: Relation, node: exp.Expression) -> Relation:
    """The relation with the column names that its alias gives: `AS x (a, b)`."""
    alias = node.args.get("alias")
    given = [column.name.lower() for column in alias.columns] if alias else []
    names = dict(zip(relation.columns, given, strict=False))
    if not names:
        return relation
    rows = tuple({names.get(column, column): value for column, value in row.items()} for row in relation.rows)
    return Relation(tuple(names.get(column, column) for column in relation.columns), rows)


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
    if isinstance(node, exp.Table):
        name = node.name.lower()
        relation = None if node.db else context.ctes.get(name)
        relation = relation or VIEWS.get(name) or Relation((), ({},))
        alias = node.alias_or_name
    elif isinstance(node, exp.Query):
        alias, relation = node.alias, _relation(node, context.outer, context.ctes)
    else:
        raise MixedCurrencies(SIMPLER_FIX)
    return alias.lower() or f"?{id(node)}", _renamed(relation, node)


def _join(worlds: list[World], join: exp.Join, alias: str, relation: Relation, context: Context) -> list[World]:
    side = (join.side or "").upper()
    condition, using = join.args.get("on"), [exp.column(column.name) for column in join.args.get("using") or []]
    result, matched = [], set()
    for world in worlds:
        before = len(result)
        for index, row in enumerate(relation.rows):
            _spend(len(world) + 1)
            joined = context.on([{**world, alias: row}])
            sides = context.on([{alias: row}]), context.on([world])
            same = [_equal(*(_lookup(side, key) for side in sides)) for key in using]
            if False in same or (condition is not None and _condition(condition, joined) is False):
                continue
            matched.add(index)
            result += joined.worlds
        if len(result) == before and side in ("LEFT", "FULL"):
            result.append({**world, alias: dict.fromkeys(relation.columns, NULL)})
    if side in ("RIGHT", "FULL") and worlds:
        empty = {name: dict.fromkeys(row, NULL) for name, row in worlds[0].items()}
        result += [{**empty, alias: row} for index, row in enumerate(relation.rows) if index not in matched]
    return result


def _limit(node: exp.Expression) -> int | None:
    """The rows the statement keeps; None when they are all that the answer could show."""
    limit = node.args.get("limit")
    if limit is None:
        return None
    count = limit.args.get("count") if isinstance(limit, exp.Fetch) else limit.expression
    try:
        kept = int(count.name)
    except (AttributeError, ValueError):
        return 1
    return None if kept >= MANY_ROWS else kept


def _ordinal(node: exp.Expression) -> int | None:
    return int(node.name) - 1 if isinstance(node, exp.Literal) and not node.is_string and node.name.isdigit() else None


def _projections(select: exp.Select, relations: dict[str, Relation]) -> dict[str, exp.Expression]:
    """The output columns, with the stars spelled out and a mark in the names that are repeated or missing."""
    result: dict[str, exp.Expression] = {}
    for index, node in enumerate(select.expressions):
        if node.is_star and isinstance(node, (exp.Star, exp.Column)):
            wanted = node.table.lower() if isinstance(node, exp.Column) else ""
            for alias, relation in relations.items():
                if not wanted or wanted == alias:
                    for name in relation.columns:
                        result[f"{name}?{index}{alias}" if name in result else name] = exp.column(name, table=alias)
        else:
            name = node.alias_or_name.lower()
            result[f"{name}?{index}" if name in result or not name else name] = node
    return result


def _with(node: exp.Expression, outer: Context | None, ctes: dict[str, Relation]) -> dict[str, Relation]:
    clause = node.args.get("with_")
    if clause is None:
        return ctes
    ctes = dict(ctes)
    for cte in clause.expressions:  # `assistant_sql` only accepts them at the start and without RECURSIVE
        ctes[cte.alias.lower()] = _renamed(_relation(cte.this, outer, ctes), cte)
    return ctes


def _relation(node: exp.Expression, outer: Context | None, ctes: dict[str, Relation]) -> Relation:
    _spend(10)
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
        raise MixedCurrencies(SIMPLER_FIX)

    def resolve(key: exp.Expression) -> exp.Expression | None:
        position = _ordinal(key)
        return exp.column(relation.columns[position]) if position in range(len(relation.columns)) else None

    rows = [Context([{"": row}], outer, [], ctes) for row in relation.rows]
    _check_cut(node, _order_keys(node, resolve), rows, relation.rows)
    return relation


def _select(select: exp.Select, outer: Context | None, ctes: dict[str, Relation]) -> Relation:
    base = Context([{}], outer, [], ctes)
    relations: dict[str, Relation] = {}
    source = select.args.get("from_")
    if source is not None:
        joins = select.args.get("joins") or []
        if select.args.get("laterals") or any(join.method for join in joins):  # LATERAL and NATURAL
            raise MixedCurrencies(SIMPLER_FIX)
        alias, first = _source(source.this, base)
        relations[alias] = first
        base.worlds = [{alias: row} for row in first.rows]
        for join in joins:
            alias, joined = _source(join.this, base)
            relations[alias] = joined
            base.worlds = _join(base.worlds, join, alias, joined, base)
        if "fx_rates" in _tables(select) and _tables(select) & ACCOUNT_VIEWS:
            raise _refuse("La unión con fx_rates pierde los días sin tasa", CONVERSION_FIX)

    exact = source is not None and len(relations) == 1 and first.exact
    where = select.args.get("where")
    if where is not None:
        kept = [(world, _condition(where.this, base.on([world]))) for world in base.worlds]
        base.worlds = [world for world, result in kept if result is not False]
        exact = exact and all(result is not None for _, result in kept)

    output = _projections(select, relations)
    group, having = select.args.get("group"), select.args.get("having")

    def from_output(node: exp.Expression) -> exp.Expression | None:
        position = _ordinal(node)
        if position is not None:
            return [*output.values()][position] if position < len(output) else None
        return output.get(node.name.lower()) if isinstance(node, exp.Column) and not node.table else None

    order, keys = _order_keys(select, from_output), []
    computed = [*output.values(), *(key for key, _ in order)]
    if group is not None or having is not None or any(_has_aggregate(node) for node in computed):
        # GROUP BY reads a bare name as a column of the sources first, and as an output column otherwise. The keys of
        # ROLLUP and CUBE are left out: they also give rows with everything together.
        known = {name for world in base.worlds for row in world.values() for name in row}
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

    result = [{name: _value(node, row) for name, node in output.items()} for row in rows]
    others = [key for key in keys if any(_value(key, base.on([world])).kind != "text" for world in base.worlds)]
    if group is not None and not others:
        small = _limit(select) is None or _limit(select) >= len(rows)  # one row per currency: none is left out
    else:  # few enough rows for all of them to be shown, when nothing cuts them
        few = all(isinstance(key, exp.Column) and key.name.lower() in FEW_VALUES for key in others)
        small = group is not None and few and select.args.get("limit") is None and select.parent is None
    if not small:
        _check_cut(select, order, rows, result, from_output)
    exact = exact and group is None and having is None and _limit(select) is None
    return Relation(tuple(output), _distinct(result), exact)


def _check_cut(
    node: exp.Expression,
    keys: list[Key],
    rows: list[Context],
    result: Iterable[Row],
    resolve: Resolver = lambda _: None,
) -> None:
    """Refuse an order, or a LIMIT, that shows one currency and leaves the other one out."""
    limit, distinct = _limit(node), node.args.get("distinct")
    on = distinct.args.get("on") if isinstance(distinct, exp.Distinct) else None  # in a UNION it is a flag
    if on is not None:
        firsts = [resolve(part) or part for part in (on.expressions if isinstance(on, exp.Tuple) else [on])]
        keys, cut_outside = keys[len(firsts) :], False
    else:
        firsts, cut_outside = [], node.parent is not None  # the order of a subquery only serves to cut it
        while keys and all(_value(keys[0][0], row).kind == "text" for row in rows):
            firsts.append(keys.pop(0)[0])
    parts: dict[tuple[str, ...], list[Context]] = {}
    for row in rows:
        parts.setdefault(_label(firsts, row), []).append(row)
    units = {unit for row in result for value in row.values() for unit in value.units}
    least = len(parts) if on is not None else MANY_ROWS if len(parts) > 1 else 1 if keys else len(units)
    if limit is not None and limit < least or cut_outside and len(parts) > 1:
        raise _refuse("El orden o el LIMIT deja fuera una moneda", RANKING_FIX)
    for part in parts.values():
        _check_order(keys, part)


def _unit_named(text: str) -> str:
    """The currency that a text or a column name says, if it says only one."""
    words = set(re.split(r"[^a-zó]+", text.lower()))
    said = [unit for unit, names in UNIT_NAMES.items() if words & names]
    return said[0] if len(said) == 1 else ""


def _check_labels(relation: Relation) -> None:
    """Every amount of the result says its currency, in its row or in the name of its column, and says the truth."""
    for row in relation.rows:
        labels = {_unit_named(value.text) for value in row.values() if value.kind == "text"}
        for column, value in row.items():
            name = column.split("?")[0]
            said = FIXED_UNITS.get(name) or _unit_named(name)
            if value.kind != "money" or value.units == {said} or not said and value.units <= labels:
                continue
            problem = f"dice {said} pero trae {'/'.join(value.units)}" if said else "no dice en qué moneda está"
            fix = BUDGET_FIX if "budget" in value.tags else LABEL_FIX
            raise _refuse(f"La columna {name or 'sin nombre'} {problem}", fix)


def check(tree: exp.Expression) -> None:
    """Refuse a statement that `assistant_sql.check` accepted if a figure mixes currencies or hides its own."""
    _steps.set([MAX_STEPS])
    try:
        _check_labels(_relation(tree, None, {}))
    except RecursionError as error:
        raise MixedCurrencies(SIMPLER_FIX) from error
