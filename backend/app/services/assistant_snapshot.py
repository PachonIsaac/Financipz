"""The figures that the assistant gives its opinion on, computed here and not by the model.

A model of this size is bad at arithmetic, so it gets a short text where every total, comparison, average and
projection is already done, and only has to interpret it. The data comes from fixed queries over the `llm` views,
through the same read-only engine as the queries that the model writes.

Rules, the same as in the application (`domain.flow`, `domain.wealth`, `domain.envelopes`):
* Everything is in pesos: `amount_cop` uses the rate of each day, and what has no rate is left out and said so.
* Spending is the expenses plus the transfers classified as one; exchange accounts stay out of the cash flow.
* Available money does not include what the envelopes set apart.

The month in progress is only compared with the same days of other months, never with a complete one.
"""

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Any

from sqlalchemy import Engine

from app.domain.entities import AccountType
from app.domain.envelopes import effective_reserved, months_left, suggested_monthly
from app.domain.periods import add_months, month_bounds, month_start
from app.domain.wealth import AVAILABLE_TYPES
from app.services import assistant_figures, assistant_sql

HISTORY_MONTHS = 6
MAX_MOVES = 6000
# A month counts as complete when the records start in its first days.
FIRST_DAYS = 5
SHOWN_CATEGORIES = 8
# Lines of budgets and of envelopes, so that the text always fits in the context of the model.
SHOWN_LINES = 8
SMALL_EXPENSE = Decimal(25_000)
# A change matters when it is large for the category and also for the whole spending.
NOTABLE_CHANGE = Decimal("0.25")
NOTABLE_SHARE = Decimal("0.03")
CUT = Decimal("0.20")
CUSHION_MONTHS = 3
SOON_DAYS = 60
UNCATEGORIZED = "Sin categoría"
MONTHS = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre",
    "diciembre",
)  # fmt: skip
ZERO = Decimal(0)

QUERIES = {
    "accounts": "SELECT name, type, currency, archived, include_in_balance, balance, balance_cop FROM accounts",
    "moves": (
        "SELECT day, type, amount, amount_cop, currency, category, merchant, note, account, target_account, "
        "classification FROM transactions "
        "WHERE type IN ('income', 'expense', 'transfer') AND day >= '{start}' AND day <= '{today}' ORDER BY day DESC"
    ),
    "first": "SELECT MIN(day) AS day FROM transactions",
    "budgets": "SELECT category, limit_amount FROM budgets WHERE month = '{month}' ORDER BY limit_amount DESC",
    "envelopes": (
        "SELECT name, account, target_amount, due_date, archived, held, currency FROM envelopes "
        "ORDER BY due_date NULLS LAST, name"
    ),
    "crypto": (
        "SELECT asset, value_usd, day FROM crypto_balances WHERE day = (SELECT MAX(day) FROM crypto_balances) "
        "ORDER BY value_usd DESC NULLS LAST"
    ),
    "rate": "SELECT day, value FROM fx_rates WHERE currency = 'USD' AND day <= '{today}' ORDER BY day DESC LIMIT 1",
    # The holdings are worth what they were on the day of their snapshot, as in the application.
    "crypto_rate": (
        "SELECT day, value FROM fx_rates WHERE currency = 'USD' AND day <= (SELECT MAX(day) FROM crypto_balances) "
        "ORDER BY day DESC LIMIT 1"
    ),
    "trades": (
        "SELECT day, side, total_cop FROM crypto_trades WHERE day >= '{start}' AND day < '{month}' "
        "AND total_cop IS NOT NULL"
    ),
}
NUMBERS = frozenset(
    {"amount", "amount_cop", "balance", "balance_cop", "limit_amount", "target_amount", "held", "value_usd", "value",
     "total_cop"}
)  # fmt: skip


@dataclass(frozen=True)
class Move:
    day: date
    kind: str  # income, expense or payment (of a credit card)
    amount: Decimal | None  # in pesos; None when a movement in dollars has no rate
    original: Decimal
    category: str
    merchant: str
    on_card: bool


@dataclass(frozen=True)
class Data:
    today: date
    moves: list[Move]
    first_day: date | None
    accounts: list[dict[str, Any]] = field(default_factory=list)
    budgets: list[dict[str, Any]] = field(default_factory=list)
    envelopes: list[dict[str, Any]] = field(default_factory=list)
    crypto: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    rate: Decimal | None = None
    crypto_rate: Decimal | None = None
    truncated: bool = False

    @property
    def empty(self) -> bool:
        return not self.moves and not self.crypto and all(not account["balance"] for account in self.accounts)


def load(engine: Engine, today: date) -> Data:
    """Read everything the snapshot needs, with one read-only query per view."""
    month = month_start(today)
    dates = {"today": today, "month": month, "start": add_months(month, -HISTORY_MONTHS)}
    results = assistant_sql.run_all(engine, [sql.format(**dates) for sql in QUERIES.values()], MAX_MOVES)
    found = {
        name: [{key: _typed(key, value) for key, value in zip(columns, row)} for row in rows]
        for name, (columns, rows) in zip(QUERIES, results)
    }

    types = {account["name"]: account["type"] for account in found["accounts"]}
    return Data(
        today=today,
        moves=[move for row in found["moves"] if (move := _move(row, types)) is not None],
        first_day=found["first"][0]["day"] if found["first"] else None,
        accounts=found["accounts"],
        budgets=found["budgets"],
        envelopes=[row for row in found["envelopes"] if not row["archived"] or row["held"]],
        crypto=found["crypto"],
        trades=found["trades"],
        rate=found["rate"][0]["value"] if found["rate"] else None,
        crypto_rate=found["crypto_rate"][0]["value"] if found["crypto_rate"] else None,
        truncated=len(found["moves"]) == MAX_MOVES,
    )


def _typed(column: str, value: Any) -> Any:
    if value is None:
        return None
    if column in NUMBERS:
        return Decimal(str(value))
    return date.fromisoformat(value) if column in ("day", "due_date") else value


def _label(text: str | None, size: int = 32) -> str:
    """A name that came from outside (an email, an SMS), short, in one line and without anything like a tag."""
    return re.sub(r"[\s<>«»\"]+", " ", text or "").strip()[:size].strip()


def _move(row: dict[str, Any], types: dict[str, str]) -> Move | None:
    source = types.get(row["account"])
    if source == AccountType.EXCHANGE:
        return None
    kind = row["type"]
    if kind == "transfer":
        if row["classification"] == "expense":
            kind = "expense"
        elif types.get(row["target_account"]) == AccountType.CREDIT_CARD:
            kind = "payment"
        else:
            return None
    return Move(
        day=row["day"],
        kind=kind,
        amount=row["amount_cop"],
        original=row["amount"],
        category=_label(row["category"]) or UNCATEGORIZED,
        merchant=_label(row["merchant"]) or _label(row["note"]),
        on_card=source == AccountType.CREDIT_CARD,
    )


# --- Writing figures ---


def cop(value: Decimal) -> str:
    whole = f"{abs(value):,.0f}".replace(",", ".")
    return f"-${whole}" if value < 0 and whole != "0" else f"${whole}"


def usd(value: Decimal) -> str:
    return f"US${value:,.2f}".translate(str.maketrans(",.", ".,"))


def times(value: Decimal) -> str:
    return f"{value:.1f}".replace(".", ",")


def percent(part: Decimal, whole: Decimal) -> str:
    return f"{part / whole * 100:.0f}%"


def change(now: Decimal, before: Decimal) -> str:
    """How much something moved, in brackets, or nothing when there is too little to compare with."""
    if before < 10_000:
        return ""
    moved = (now - before) / before * 100
    return " (igual)" if abs(moved) < 1 else f" ({moved:+.0f}%)"


def month_name(month: date) -> str:
    return MONTHS[month.month - 1]


def count_months(count: int) -> str:
    return f"{count} mes completo" if count == 1 else f"{count} meses completos"


def purchases(count: int) -> str:
    return "1 compra" if count == 1 else f"{count} compras"


def fold(text: str) -> str:
    """Lower case without accents, to compare what the person types with the names in the data."""
    plain = unicodedata.normalize("NFD", text.lower())
    return "".join(char for char in plain if unicodedata.category(char) != "Mn")


def words(text: str) -> set[str]:
    """The words that can identify a name, without the plural."""
    return {word.rstrip("s") for word in re.findall(r"\w{4,}", fold(text))}


# --- Computing ---


def total(moves: Iterable[Move]) -> Decimal:
    return sum((move.amount for move in moves if move.amount is not None), ZERO)


@dataclass(frozen=True)
class Fixed:
    """A charge that comes about once a month for about the same amount."""

    merchant: str
    category: str
    amount: Decimal
    day: int
    seen: bool  # already charged this month


@dataclass(frozen=True)
class CategoryChange:
    name: str
    now: list[Move]
    usual: Decimal  # spent on average up to the same day
    usual_count: Decimal
    monthly: Decimal  # average of the complete months
    notable: bool

    @property
    def spent(self) -> Decimal:
        return total(self.now)

    @property
    def extra(self) -> Decimal:
        return self.spent - self.usual


class Figures:
    """What is computed once and used by several parts of the text."""

    def __init__(self, data: Data) -> None:
        self.data = data
        self.today = data.today
        self.month = month_start(data.today)
        self.days = (month_bounds(self.month)[1] - self.month).days
        self.by_month: dict[date, list[Move]] = defaultdict(list)
        for move in data.moves:
            self.by_month[month_start(move.day)].append(move)
        self.complete = self._complete_months()

        self.income, self.expenses = self.to_date(self.month, "income"), self.to_date(self.month, "expense")
        self.usual_income = self.average(lambda month: self.to_date(month, "income"))
        self.usual_expenses = self.average(lambda month: self.to_date(month, "expense"))
        self.monthly_income = self.average(lambda month: total(self.of(month, "income")))
        self.monthly_expenses = self.average(lambda month: total(self.of(month, "expense")))
        self.monthly_net = self.monthly_income - self.monthly_expenses
        # What there is so far plus what usually comes after this day: unlike a straight line, it knows that the
        # rent is paid once.
        self.projected_income = self.income + self.monthly_income - self.usual_income
        self.projected_expenses = self.expenses + self.monthly_expenses - self.usual_expenses
        # What is bought with the cards and what is paid to them in a usual month.
        self.card_bought = self.average(lambda month: total(m for m in self.of(month, "expense") if m.on_card))
        self.card_paid = self.average(lambda month: total(self.of(month, "payment")))
        self.fixed = self._fixed()
        self.categories = self._categories()
        self.cuts = self._cuts()
        self._wealth()
        self.debt_grows = self.debt > 0 and self.card_bought > self.card_paid * Decimal("1.05")

    def _complete_months(self) -> list[date]:
        first = self.data.first_day
        if first is None:
            return []
        start = month_start(first) if first.day <= FIRST_DAYS else add_months(month_start(first), 1)
        months = [add_months(self.month, -back) for back in range(HISTORY_MONTHS, 0, -1)]
        return [month for month in months if month >= start and self.by_month.get(month)]

    def average(self, value: Callable[[date], Decimal]) -> Decimal:
        return sum((value(month) for month in self.complete), ZERO) / max(len(self.complete), 1)

    def of(self, month: date, kind: str) -> list[Move]:
        return [move for move in self.by_month.get(month, []) if move.kind == kind]

    def same_days(self, month: date, kind: str) -> list[Move]:
        """The movements of a month up to the day of the month that today is."""
        last = self.today.day if self.today.day < self.days else 31
        return [move for move in self.of(month, kind) if move.day.day <= last]

    def to_date(self, month: date, kind: str) -> Decimal:
        return total(self.same_days(month, kind))

    def _fixed(self) -> list[Fixed]:
        groups: dict[str, list[Move]] = defaultdict(list)
        for move in self.data.moves:
            if move.kind == "expense" and move.amount and move.merchant:
                groups[fold(move.merchant)].append(move)
        found = []
        for moves in groups.values():
            past = [move for move in moves if month_start(move.day) in self.complete]
            months = {month_start(move.day) for move in past}
            if len(months) < max(3, len(self.complete) * 0.6) or len(past) > len(months) * 1.2:
                continue
            middle = Decimal(median(move.amount for move in past))
            alike = [move for move in past if abs(move.amount - middle) <= middle * Decimal("0.2")]
            if len(alike) < len(past) * 0.8:
                continue
            found.append(
                Fixed(
                    merchant=past[0].merchant,
                    category=Counter(move.category for move in past).most_common(1)[0][0],
                    amount=middle,
                    day=round(median(move.day.day for move in past)),
                    seen=any(month_start(move.day) == self.month for move in moves),
                )
            )
        return sorted(found, key=lambda item: -item.amount)

    def _categories(self) -> list[CategoryChange]:
        now, before, whole = defaultdict(list), defaultdict(list), defaultdict(list)
        for move in self.same_days(self.month, "expense"):
            now[move.category].append(move)
        for month in self.complete:
            for move in self.same_days(month, "expense"):
                before[move.category].append(move)
            for move in self.of(month, "expense"):
                whole[move.category].append(move)
        count = Decimal(max(len(self.complete), 1))
        floor = max(self.monthly_expenses * NOTABLE_SHARE, Decimal(50_000))
        found = []
        for name in {*now, *whole}:
            usual = total(before[name]) / count
            moved = abs(total(now[name]) - usual)
            notable = bool(self.complete) and moved >= floor and moved >= usual * NOTABLE_CHANGE
            found.append(
                CategoryChange(name, now[name], usual, len(before[name]) / count, total(whole[name]) / count, notable)
            )
        return sorted(found, key=lambda item: (-item.spent, item.name))

    def _cuts(self) -> list[tuple[str, Decimal]]:
        """What cutting a part of the largest categories would save in a month, without counting their fixed charges."""
        fixed: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for charge in self.fixed:
            fixed[charge.category] += charge.amount
        known = [item for item in self.categories if item.name != UNCATEGORIZED]
        largest = sorted(((item.monthly - fixed[item.name], item.name) for item in known), reverse=True)[:3]
        return [(name, amount * CUT) for amount, name in largest if amount >= 50_000]

    def _wealth(self) -> None:
        """Available money, card debt and loans as `domain.wealth` defines them, from the balances of the views."""
        held: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for envelope in self.data.envelopes:
            held[envelope["account"]] += envelope["held"]
        self.available = self.reserved = self.debt = self.lent = self.dollars = ZERO
        self.cards: list[tuple[str, Decimal]] = []
        self.unvalued: dict[str, Decimal] = {}
        for account in self.data.accounts:
            if not account["include_in_balance"] or account["type"] in (AccountType.EXCHANGE, AccountType.SYSTEM):
                continue
            balance, in_pesos = account["balance"], account["balance_cop"]
            if in_pesos is None:
                if balance:
                    self.unvalued[account["name"]] = balance
            elif account["type"] in AVAILABLE_TYPES:
                kept = effective_reserved(held.pop(account["name"], ZERO), balance)
                kept_in_pesos = in_pesos * kept / balance if kept else ZERO
                self.available += in_pesos - kept_in_pesos
                self.reserved += kept_in_pesos
                self.dollars += in_pesos if account["currency"] == "USD" else ZERO
            elif account["type"] == AccountType.CREDIT_CARD and balance < 0:
                self.debt -= in_pesos
                self.cards.append((_label(account["name"]), -in_pesos))
            elif account["type"] == AccountType.LOAN:
                self.lent += in_pesos
        self.envelopes_missing = sum(
            (
                max(row["target_amount"] - row["held"], ZERO)
                for row in self.data.envelopes
                if row["target_amount"] and row["currency"] == "COP"
            ),
            ZERO,
        )
        self.crypto_usd = sum((row["value_usd"] for row in self.data.crypto if row["value_usd"] is not None), ZERO)
        self.crypto = self.crypto_usd * self.data.crypto_rate if self.data.crypto_rate else ZERO
        self.assets = self.available + self.reserved + self.crypto


# --- Writing the parts ---


def render(data: Data, question: str = "", earlier: Iterable[str] = ()) -> str:
    """The snapshot as text. The question adds the detail of what it mentions: a category, a merchant, an amount.

    `earlier` are the previous questions, oldest first: "¿y si lo pago a cuotas?" is about the amount given before.
    """
    figures = Figures(data)
    # With an amount, the words are about what the person wants to buy and not about a category.
    amounts = assistant_figures.amounts(question)
    parts = [
        ("PERIODO", _period(figures)),
        ("LECTURA", _reading(figures)),
        ("QUÉ TIENE SENTIDO HACER, EN ORDEN", _plan(figures)),
        ("FLUJO DEL MES", _flow(figures)),
        ("GASTO POR CATEGORÍA ESTE MES", _by_category(figures)),
        ("GASTOS MÁS GRANDES DEL MES (sin los fijos)", _largest(figures)),
        ("GASTOS FIJOS DETECTADOS", _fixed_charges(figures)),
        ("GASTOS PEQUEÑOS", _small(figures)),
        ("PRESUPUESTOS DEL MES", _budgets(figures)),
        ("DINERO Y DEUDA HOY", _money(figures)),
        ("CAJITAS (plata apartada)", _envelopes(figures)),
        ("INVERSIÓN Y DÓLARES", _investments(figures)),
        ("CUÁNTO PODRÍA AHORRAR", _savings(figures)),
        ("DETALLE DE LO QUE MENCIONA LA PREGUNTA", [] if amounts else _mentioned(figures, question)),
        ("CUENTAS CON EL MONTO DE LA PREGUNTA", _asked_amount(figures, [question, *reversed([*earlier])])),
        ("LÍMITES DE LOS DATOS", _limits(figures)),
    ]
    return "\n\n".join(f"{title}\n" + "\n".join(lines) for title, lines in parts if lines)


def _period(f: Figures) -> list[str]:
    day = f.today.day
    ending = " y no ha terminado" if day < f.days else ""
    lines = [f"Hoy es {day} de {month_name(f.today)} de {f.today.year}: el mes va en el día {day} de {f.days}{ending}."]
    if len(f.complete) == 1:
        lines.append(f"«Usual» es lo de {month_name(f.complete[0])}, el único mes completo.")
    elif f.complete:
        lines.append(
            f"«Usual» es el promedio de {count_months(len(f.complete))} ({month_name(f.complete[0])} a "
            f"{month_name(f.complete[-1])})."
        )
    if f.complete:
        lines.append(f"«A esta fecha» es hasta el mismo día {day} de cada mes.")
    return lines


def _flow(f: Figures) -> list[str]:
    if not f.data.moves:
        return []
    previous = add_months(f.month, -1)
    lines = []
    for name, now, usual, kind in (
        ("Ingresos", f.income, f.usual_income, "income"),
        ("Gastos", f.expenses, f.usual_expenses, "expense"),
    ):
        line = f"{name} hasta hoy: {cop(now)}"
        if f.complete:
            line += f"; usual a esta fecha {cop(usual)}{change(now, usual)}"
        if previous in f.complete:
            before = f.to_date(previous, kind)
            line += f"; {month_name(previous)} a esta fecha {cop(before)}{change(now, before)}"
        lines.append(f"{line}.")
    net = f.income - f.expenses
    later = f.monthly_income - f.usual_income
    if later >= f.monthly_income * Decimal("0.1") > 0:
        lines.append(
            f"Todavía no ha llegado lo que te suele entrar después de esta fecha, {cop(later)}: el resultado del mes "
            "se mira en el cierre estimado."
        )
    else:
        lines.append(f"Neto hasta hoy (ingresos menos gastos): {cop(net)}{_rate(net, f.income)}.")
    if not f.complete:
        return lines
    if f.today.day < f.days:
        left = f.projected_income - f.projected_expenses
        lines.append(
            f"Cierre estimado del mes: ingresos {cop(f.projected_income)}, gastos {cop(f.projected_expenses)}, "
            f"neto {cop(left)}{_rate(left, f.projected_income)}."
        )
    lines.append(
        f"Mes completo usual: ingresos {cop(f.monthly_income)}, gastos {cop(f.monthly_expenses)}, "
        f"neto {cop(f.monthly_net)}{_rate(f.monthly_net, f.monthly_income)}."
    )
    if len(f.complete) > 1:
        nets = [(month, total(f.of(month, "income")) - total(f.of(month, "expense"))) for month in f.complete]
        lines.append("Neto por mes: " + ", ".join(f"{month_name(month)} {cop(value)}" for month, value in nets) + ".")
    return lines


def _rate(net: Decimal, income: Decimal) -> str:
    return f" (queda el {percent(net, income)} de lo que entró)" if income > 0 and net > 0 else ""


def _once(item: CategoryChange) -> Move | None:
    """The purchase that explains by itself why a category went up, if there is one."""
    biggest = max(item.now, key=lambda move: move.amount or ZERO, default=None)
    if biggest is None or item.extra <= 0 or len(item.now) > item.usual_count + 3:
        return None
    return biggest if (biggest.amount or ZERO) >= item.extra * Decimal("0.7") else None


def _why(item: CategoryChange) -> str:
    """Whether a category went up because of one purchase, of buying more often, or of paying more each time."""
    if not item.now:
        return "sin compras este mes"
    if once := _once(item):
        name = once.merchant or "sin nombre"
        return f"casi todo es una sola compra puntual, ya hecha, de {cop(once.amount or ZERO)} en «{name}»"
    each = item.spent / len(item.now)
    text = f"{purchases(len(item.now))} frente a {item.usual_count:.0f} usuales"
    if item.usual_count < 1:
        return text
    before = item.usual / item.usual_count
    text += f", {cop(each)} cada una frente a {cop(before)}"
    often, dearer = len(item.now) >= item.usual_count * Decimal("1.3"), each >= before * Decimal("1.15")
    if item.extra <= 0 or not (often or dearer):
        return text
    if not often:
        return f"{text}: compras más caro"
    return f"{text}: compras más veces " + ("y más caro" if dearer else "pero no más caro")


def _reading(f: Figures) -> list[str]:
    """What the figures mean, decided by rules: the model tends to call a good month bad, and the other way around."""
    if not f.complete:
        return _reading_without_history(f)
    lines = [_standing(f), _this_month(f)]
    raised = sorted((item for item in f.categories if item.notable and item.extra > 0), key=lambda item: -item.extra)
    for one in raised[:3]:
        line = f"Subió {one.name}: {cop(one.extra)} más que lo usual a esta fecha; {_why(one)}"
        before = [total(m for m in f.same_days(month, "expense") if m.category == one.name) for month in f.complete]
        if not _once(one) and len(before) >= 3 and one.spent > max(before):
            line += f". Es la primera vez en {len(before) + 1} meses que llega tan alto"
        lines.append(f"{line}.")
    lowered = sorted((item for item in f.categories if item.notable and item.extra < 0), key=lambda item: item.extra)
    lines += [f"Bajó {item.name}: {cop(-item.extra)} menos que lo usual a esta fecha." for item in lowered[:2]]
    if f.debt_grows:
        gap = f.card_bought - f.card_paid
        lines.append(
            f"La deuda de tarjetas crece unos {cop(gap)} al mes: compras {cop(f.card_bought)} y abonas "
            f"{cop(f.card_paid)}. A ese ritmo, en 6 meses pasaría de {cop(f.debt)} a {cop(f.debt + gap * 6)}, sin "
            "contar intereses."
        )
    elif f.debt and f.debt <= f.card_bought * Decimal("1.5"):
        lines.append(
            f"La deuda de tarjetas ({cop(f.debt)}) es más o menos un mes de compras y la vas pagando: no es problema."
        )
    elif f.debt > max(f.available, ZERO):
        lines.append(f"Debes más en tarjetas ({cop(f.debt)}) de lo que tienes disponible ({cop(f.available)}).")
    gap = max(-f.monthly_net, f.card_bought - f.card_paid if f.debt_grows else ZERO)
    cuts = sum((saved for _, saved in f.cuts), ZERO)
    if gap > 0 and cuts:
        enough = "alcanzaría para cerrar" if cuts >= gap else "ayuda, pero no alcanza para cerrar"
        names = ", ".join(name for name, _ in f.cuts)
        lines.append(f"Recortar 20% en {names} libera {cop(cuts)} al mes: {enough} ese hueco de {cop(gap)}.")
    lines += _due_soon(f)
    spare = f.available - f.debt - f.monthly_expenses * 6
    if f.monthly_net > 0 and spare > f.monthly_expenses:
        lines.append(
            f"Aun guardando 6 meses de gastos ({cop(f.monthly_expenses * 6)}) y pagando la deuda, tienes {cop(spare)} "
            "quietos, sin un destino definido."
        )
    return lines


def _plan(f: Figures) -> list[str]:
    """What makes sense to do, in order. The model chooses from it what answers the question."""
    loose = next((item.spent for item in f.categories if item.name == UNCATEGORIZED), ZERO)
    label = f"Ponerles categoría a los {cop(loose)} que no la tienen: sin eso no se sabe en qué se va la plata."
    if not f.complete:
        steps = [label] if loose else []
        steps.append("No comprometerte con cuotas ni gastos fijos nuevos hasta ver un mes completo de principio a fin.")
        return [f"{place}. {step}" for place, step in enumerate(steps, 1)]

    steps = []
    saved = sum((amount for _, amount in f.cuts), ZERO)
    names = ", ".join(name for name, _ in f.cuts)
    if f.debt_grows:
        gap = f.card_bought - f.card_paid
        steps.append(
            f"Frenar la tarjeta: no comprar con ella más de lo que le abonas ({cop(f.card_paid)} al mes). Son "
            f"{cop(gap)} menos al mes de compras a crédito."
        )
        if saved:
            step = f"Recortar 20% en {names}: {cop(saved)} al mes"
            if saved < gap:
                step += (
                    f". Los {cop(gap - saved)} que faltan para frenar la deuda tendrían que salir de otro gasto o de "
                    "más ingresos"
                )
            steps.append(f"{step}.")
    elif f.monthly_net <= 0 and saved:
        steps.append(f"Recortar 20% en {names}: {cop(saved)} al mes.")
    for item in sorted(f.categories, key=lambda item: -item.extra)[:3]:
        if item.notable and item.extra > 0 and item.name != UNCATEGORIZED and not _once(item):
            steps.append(
                f"Volver {item.name} a lo usual a esta fecha, unas {item.usual_count:.0f} compras en vez de "
                f"{len(item.now)}: {cop(item.extra)} menos que este mes."
            )
    cushion, net = f.monthly_expenses * CUSHION_MONTHS, f.available - f.debt
    if f.monthly_net > 0 and not f.debt_grows and net < cushion:
        months = max(1, round((cushion - net) / f.monthly_net))
        steps.append(
            f"Completar un colchón de {CUSHION_MONTHS} meses de gastos: faltan {cop(cushion - net)}, unos {months} "
            "meses de tu neto usual."
        )
    missing = f.envelopes_missing
    spare = net - f.monthly_expenses * 6
    if f.monthly_net > 0 and spare > f.monthly_expenses:
        step = f"Darles destino a los {cop(spare)} quietos"
        if 0 < missing < spare:
            step += f": completar las cajitas cuesta {cop(missing)} y todavía te quedan {cop(spare - missing)}"
        steps.append(f"{step}.")
    if loose >= f.expenses * Decimal("0.2") and loose:
        steps.append(label)
    return [f"{place}. {step}" for place, step in enumerate(steps, 1)]


def _due_soon(f: Figures) -> list[str]:
    """The envelopes that have to be paid soon and are not complete."""
    lines = []
    for row in f.data.envelopes:
        target, due = row["target_amount"], row["due_date"]
        if not target or not due or row["currency"] != "COP" or row["held"] >= target:
            continue
        missing, days = target - row["held"], (due - f.today).days
        if 0 <= days <= SOON_DAYS:
            enough = "sale de lo disponible" if missing <= f.available * Decimal("0.5") else (
                f"es casi todo o más de lo que tienes disponible ({cop(f.available)})"
            )
            lines.append(f"{_label(row['name'])} se paga en {days} días y faltan {cop(missing)}: {enough}.")
    return lines


def _reading_without_history(f: Figures) -> list[str]:
    if not f.data.first_day:
        return []
    days = (f.today - f.data.first_day).days + 1
    return [
        f"SIN HISTORIA: hay {days} días de registros. Con eso no se puede decir si vas bien o mal, ni qué es "
        "normal para ti.",
        "Que haya entrado más de lo que salió solo refleja esos días, no un hábito.",
    ]


def _standing(f: Figures) -> str:
    """The situation behind the month: what is left of a usual month, the cushion and the debt."""
    net = f.available - f.debt
    left = f"de un mes usual te sobran {cop(f.monthly_net)}"
    if f.monthly_net <= 0:
        left = f"en un mes usual gastas {cop(-f.monthly_net)} más de lo que te entra"
    elif f.monthly_income:
        left += f" ({percent(f.monthly_net, f.monthly_income)} de lo que entra)"
    if net > 0 and f.monthly_expenses:
        cushion = f"descontada la deuda, tu reserva cubre {times(net / f.monthly_expenses)} meses de gastos"
    else:
        cushion = "descontada la deuda de tarjetas, no tienes reserva"
    if f.monthly_net <= 0 or f.debt_grows or net < f.monthly_expenses:
        word = "FRÁGIL"
    elif f.monthly_net >= f.monthly_income * Decimal("0.1") and net >= f.monthly_expenses * CUSHION_MONTHS:
        word = "SÓLIDA"
    else:
        word = "ESTABLE PERO JUSTA"
    return f"Situación de fondo {word}: {left}; {cushion}."


def _this_month(f: Figures) -> str:
    if f.today.day <= 7:
        return "El mes apenas empieza: lo de estos días dice poco; mejor mirar los meses completos."
    more = f.expenses - f.usual_expenses
    closing = f.projected_income - f.projected_expenses
    end = f"cerraría con {cop(closing)} a favor" if closing > 0 else f"cerraría con {cop(-closing)} en contra"
    if abs(more) < f.usual_expenses * Decimal("0.1"):
        return f"Este mes va parecido a lo usual en gastos y {end}."
    if more < 0:
        return f"Este mes va MEJOR: llevas gastados {cop(-more)} menos que lo usual a esta fecha; {end}."
    text = f"Este mes va PEOR: llevas gastados {cop(more)} más que lo usual a esta fecha; aun así {end}."
    if closing <= 0:
        return text.replace("aun así ", "")
    if more < f.available * Decimal("0.1"):
        share = percent(more, f.available)
        text += f" Esos {cop(more)} de más son solo el {share} de lo disponible: importa el hábito, no es urgente."
    return text


def _by_category(f: Figures) -> list[str]:
    lines = []
    for item in f.categories[:SHOWN_CATEGORIES]:
        if not item.now and not item.notable:
            continue
        line = f"- {item.name}: {cop(item.spent)}"
        if f.expenses:
            line += f", {percent(item.spent, f.expenses)} del gasto"
        if f.complete:
            line += f"; usual a esta fecha {cop(item.usual)}{change(item.spent, item.usual)}"
        lines.append(line)
    rest = sum((item.spent for item in f.categories[SHOWN_CATEGORIES:]), ZERO)
    if rest:
        lines.append(f"- Las demás: {cop(rest)}")
    previous = add_months(f.month, -1)
    if previous in f.complete:
        before: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for move in f.same_days(previous, "expense"):
            before[move.category] += move.amount or ZERO
        moved = sorted(f.categories, key=lambda item: -abs(item.spent - before[item.name]))[:4]
        shown = [
            f"{item.name} pasó de {cop(before[item.name])} a {cop(item.spent)}"
            for item in moved
            if abs(item.spent - before[item.name]) >= 30_000
        ]
        if shown:
            lines.append(f"Frente a los mismos días de {month_name(previous)}: {'; '.join(shown)}.")
    return lines


def _largest(f: Figures) -> list[str]:
    fixed = {fold(item.merchant) for item in f.fixed}
    past: dict[str, list[Decimal]] = defaultdict(list)
    for month in f.complete:
        for move in f.of(month, "expense"):
            if move.amount:
                past[move.category].append(move.amount)
    own = [move for move in f.of(f.month, "expense") if move.amount and fold(move.merchant) not in fixed]
    lines = []
    for move in sorted(own, key=lambda one: -one.amount)[:4]:
        line = f"- {cop(move.amount)} el {move.day.day}, {move.category}, comercio «{move.merchant or 'sin nombre'}»"
        if f.complete and move.amount >= max(f.monthly_expenses * NOTABLE_SHARE, Decimal(100_000)):
            if not past[move.category]:
                line += "; categoría sin gastos en los meses anteriores"
            elif move.amount >= 3 * median(past[move.category]):
                line += "; muy por encima de una compra típica de esa categoría"
        lines.append(line)
    return lines


def _fixed_charges(f: Figures) -> list[str]:
    if not f.fixed:
        return []
    amount = sum((item.amount for item in f.fixed), ZERO)
    names = ", ".join(f"«{item.merchant}» {cop(item.amount)}" for item in f.fixed[:6])
    share = percent(amount, f.monthly_expenses)
    lines = [
        f"{len(f.fixed)} cobros que se repiten cada mes suman {cop(amount)}, {share} del gasto usual; el resto es "
        f"variable. Los mayores: {names}."
    ]
    waiting = sum((item.amount for item in f.fixed if not item.seen and item.day > f.today.day), ZERO)
    if waiting:
        lines.append(f"Este mes faltan por llegar {cop(waiting)} de esos cobros.")
    return lines


def _small(f: Figures) -> list[str]:
    def small(month: date) -> list[Move]:
        return [move for move in f.same_days(month, "expense") if move.amount and move.amount <= SMALL_EXPENSE]

    now = small(f.month)
    if len(now) < 8:
        return []
    line = f"{len(now)} gastos de hasta {cop(SMALL_EXPENSE)} suman {cop(total(now))} este mes"
    if f.complete:
        line += f"; usual a esta fecha {cop(f.average(lambda month: total(small(month))))}"
    names = Counter(move.merchant for move in now if move.merchant).most_common(3)
    if names:
        line += ". Los más repetidos: " + ", ".join(f"«{name}» ({count})" for name, count in names)
    return [f"{line}."]


def _budgets(f: Figures) -> list[str]:
    spent = {item.name: item for item in f.categories}
    lines = []
    for budget in f.data.budgets[:SHOWN_LINES]:
        name, limit = _label(budget["category"]), budget["limit_amount"]
        item = spent.get(name)
        used = item.spent if item else ZERO
        line = f"- {name}: {cop(used)} de {cop(limit)} ({percent(used, limit)})"
        if used > limit:
            line += f", pasado por {cop(used - limit)}"
        else:
            line += f", quedan {cop(limit - used)}"
            closing = used + item.monthly - item.usual if item and f.complete and f.today.day < f.days else ZERO
            if closing > limit:
                line += f"; con lo que sueles gastar en el resto del mes cerraría en {cop(closing)}"
        lines.append(line)
    if lines:
        lines.append(f"Ha pasado el {percent(Decimal(f.today.day), Decimal(f.days))} del mes.")
    return lines


def _money(f: Figures) -> list[str]:
    if not f.data.accounts:
        return []
    line = f"Disponible para gastar (sin lo apartado en cajitas): {cop(f.available)}"
    if f.monthly_expenses and f.available > 0:
        line += f", {times(f.available / f.monthly_expenses)} meses de gastos usuales"
    lines = [f"{line}."]
    if f.debt:
        names = ", ".join(f"«{name}» {cop(value)}" for name, value in f.cards)
        lines.append(f"Deuda en tarjetas: {cop(f.debt)} ({names}).")
        lines.append(f"Disponible menos deuda: {cop(f.available - f.debt)}.")
        if f.complete:
            lines.append(f"En un mes usual compras {cop(f.card_bought)} con tarjetas y les abonas {cop(f.card_paid)}.")
        if f.monthly_net > 0 and f.debt >= f.monthly_net * Decimal("1.5"):
            lines.append(f"Con todo el neto usual, la deuda se pagaría en {f.debt / f.monthly_net:.0f} meses.")
        if f.complete and f.debt > f.card_bought * Decimal("1.5"):
            lines.append(
                f"Para salir de la deuda en 12 meses hay que abonar cada mes {cop(f.debt / 12)} más de lo que compres "
                f"con las tarjetas; en 24 meses, {cop(f.debt / 24)} más. Sin contar intereses."
            )
        lines.append("La tasa de interés de las tarjetas no está en los datos.")
    if f.lent:
        lines.append(f"Te deben {cop(f.lent)} en préstamos." if f.lent > 0 else f"Debes en préstamos {cop(-f.lent)}.")
    return lines


def _envelopes(f: Figures) -> list[str]:
    lines, needed = [], ZERO
    for row in f.data.envelopes:
        money = cop if row["currency"] == "COP" else usd
        held, target, due = row["held"], row["target_amount"], row["due_date"]
        line = f"- {_label(row['name'])}: {money(held)} apartados"
        if target:
            line += f" de {money(target)} ({percent(held, target)})"
        if due:
            line += f", para el {due.day} de {month_name(due)} de {due.year}"
        monthly = suggested_monthly(target, held, due, f.today)
        if monthly:
            left = months_left(f.today, due)
            during = "1 mes" if left == 1 else f"{left} meses"
            line += f"; faltan {money(target - held)}: {money(monthly)} al mes durante {during}"
            needed += monthly if row["currency"] == "COP" else ZERO
        elif target and held >= target:
            line += "; ya está completa"
        if len(lines) < SHOWN_LINES:
            lines.append(line)
    if needed and f.complete:
        room = "cabe en" if needed <= f.monthly_net else "es más que"
        lines.append(f"Entre todas piden {cop(needed)} al mes por ahora: {room} el neto usual ({cop(f.monthly_net)}).")
    return lines


def _investments(f: Figures) -> list[str]:
    lines = []
    if f.crypto and f.assets > 0:
        shares: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for row in f.data.crypto:
            shares[row["asset"]] += row["value_usd"] or ZERO
        names = ", ".join(f"{_label(name, 12)} {percent(value, f.crypto_usd)}" for name, value in [*shares.items()][:4])
        lines.append(
            f"Cripto: {usd(f.crypto_usd)}, {cop(f.crypto)} con la TRM de ese día; es el {percent(f.crypto, f.assets)} "
            f"de todo lo que tienes ({cop(f.assets)} entre disponible, dólares, cajitas y cripto). Se reparte "
            f"en {names}."
        )
    if f.crypto and f.assets > 0 and f.monthly_expenses:
        share, reserve = f.crypto / f.assets, f.available - f.debt
        weight = "bajo" if share < Decimal("0.1") else "considerable" if share <= Decimal("0.3") else "muy alto"
        if reserve >= f.monthly_expenses * CUSHION_MONTHS:
            covers = times(reserve / f.monthly_expenses)
            leans = f"Tu reserva no depende de ella: sin contarla cubre {covers} meses de gastos."
        else:
            leans = "Sin contarla no tienes una reserva suficiente: una caída te tocaría en un mal momento."
        lines.append(f"Peso de la cripto: {weight}. {leans}")
    if f.monthly_expenses:
        free = f.available - f.debt - f.monthly_expenses * 6 - f.envelopes_missing
        apart = "6 meses de gastos, la deuda ni lo que falta en las cajitas"
        lines.append(
            f"Plata que podrías invertir sin tocar {apart}: {cop(free)}."
            if free > 0 and f.monthly_net > 0
            else f"No tienes plata para invertir sin tocar {apart}."
        )
    if f.dollars and f.assets > 0:
        share = percent(f.dollars, f.assets)
        lines.append(f"Cuentas en dólares: {cop(f.dollars)}, el {share} de ese total; ya cuentan en lo disponible.")
    signs = {"buy": 1, "sell": -1}
    bought = sum((row["total_cop"] * signs[row["side"]] for row in f.data.trades), ZERO)
    if bought > 0 and f.complete:
        lines.append(f"Compras cripto por {cop(bought / len(f.complete))} netos al mes; no cuenta como gasto.")
    return lines


def _savings(f: Figures) -> list[str]:
    if not f.complete:
        return []
    raised = sorted((item for item in f.categories if item.notable and item.extra > 0), key=lambda item: -item.extra)
    lines = [
        f"- Volver a lo usual en {item.name}: {cop(item.extra)} menos que este mes."
        for item in raised[:2]
        if len(item.now) > 3 and item.name != UNCATEGORIZED
    ]
    lines += [
        f"- Recortar {CUT:.0%} de lo usual en {name}: {cop(saved)} al mes, {cop(saved * 12)} al año."
        for name, saved in f.cuts
    ]
    return lines


def _mentioned(f: Figures, question: str) -> list[str]:
    """The history of the categories and merchants that the question names."""
    asked = words(question)
    lines = []
    for item in f.categories:
        if not asked & words(item.name):
            continue
        if f.complete:
            spent = [total(m for m in f.of(month, "expense") if m.category == item.name) for month in f.complete]
            history = ", ".join(f"{month_name(month)} {cop(value)}" for month, value in zip(f.complete, spent))
            lines.append(f"- {item.name} en los meses completos: {history}. Promedio {cop(item.monthly)}.")
        if item.now:
            why = _why(item) if f.complete else purchases(len(item.now))
            lines.append(f"- {item.name} este mes: {why}. Por comercio: {_top_merchants(item.now)}.")
    merchants: dict[str, list[Move]] = defaultdict(list)
    for move in f.data.moves:
        if move.kind == "expense" and asked & words(move.merchant):
            merchants[move.merchant].append(move)
    for name, moves in [*merchants.items()][:3]:
        now = [move for move in moves if month_start(move.day) == f.month]
        category = Counter(move.category for move in moves).most_common(1)[0][0]
        line = f"- Comercio «{name}», que cuenta en {category}: {purchases(len(now))} y {cop(total(now))} este mes"
        if f.complete:
            past = total(move for move in moves if month_start(move.day) in f.complete)
            line += f"; en un mes usual {cop(past / len(f.complete))}"
        rest = next((item.spent for item in f.categories if item.name == category), ZERO) - total(now)
        if now and rest > 0:
            line += f". Sin él, {category} iría en {cop(rest)}"
        lines.append(f"{line}.")
    return lines[:6]


def _top_merchants(moves: list[Move]) -> str:
    groups: dict[str, list[Move]] = defaultdict(list)
    for move in moves:
        groups[move.merchant or "sin nombre"].append(move)
    top = sorted(groups.items(), key=lambda one: -total(one[1]))[:3]
    return ", ".join(f"«{name}» {cop(total(own))} en {len(own)}" for name, own in top)


def _asked_amount(f: Figures, questions: list[str]) -> list[str]:
    """What spending the amount of the latest question that gives one would mean."""
    least = {"COP": 10_000, "USD": 10}
    asked = [one for text in questions for one in assistant_figures.amounts(text) if one[1] >= least[one[0]]]
    if not asked or (asked[0][0] == "USD" and not f.data.rate):
        return []
    unit, value = asked[0]
    written = cop(value)
    if unit == "USD":
        written = f"{usd(value)} ({cop(value * f.data.rate)} con la última TRM)"
        value *= f.data.rate
    left = f.available - value
    lines = [f"CONCLUSIÓN: {_verdict(f, value)}"]
    if left < 0:
        lines.append(f"Tienes {cop(f.available)} disponibles: para {written} de contado te faltarían {cop(-left)}.")
    else:
        lines.append(f"Si gastas {written} de contado, te queda disponible {cop(left)}.")
    if f.debt and left >= 0:
        lines.append(f"Descontando la deuda de tarjetas, quedaría en {cop(left - f.debt)}.")
    if not f.monthly_expenses:
        lines.append("No hay meses completos para saber cuánto te sobra al mes.")
        return lines
    cushion = f.monthly_expenses * CUSHION_MONTHS
    if left - f.debt >= cushion:
        lines.append(f"Aun así conservas un colchón de {CUSHION_MONTHS} meses de gastos ({cop(cushion)}).")
    elif left >= 0:
        lines.append(
            f"No conservarías un colchón prudente de {CUSHION_MONTHS} meses de gastos, que en tu caso son "
            f"{cop(cushion)}."
        )
    if f.monthly_net > 0:
        parts = ", ".join(
            f"{count} de {cop(value / count)} ({percent(value / count, f.monthly_net)} del neto usual)"
            for count in (6, 12)
        )
        lines += [
            f"Equivale a {times(value / f.monthly_net)} meses de tu neto usual ({cop(f.monthly_net)}).",
            f"En cuotas sin interés: {parts}.",
        ]
    else:
        parts = ", ".join(f"{count} de {cop(value / count)}" for count in (6, 12))
        lines.append(f"En cuotas sin interés: {parts}. Hoy no te sobra nada al mes, así que serían más deuda.")
    return lines


def _verdict(f: Figures, value: Decimal) -> str:
    """Whether an expense fits, which the model would otherwise decide by the mood of the month."""
    left = f.available - f.debt - value
    if f.available < value:
        return "no te alcanza."
    if not f.monthly_expenses:
        return "te alcanza hoy, pero sin un mes completo de registros no se sabe qué tan seguro es."
    if f.debt_grows:
        return "te alcanza, pero no es buena idea mientras la deuda de tarjetas siga creciendo."
    if f.monthly_net > 0 and left >= f.monthly_expenses * 6:
        return "cabe con holgura, sin tocar 6 meses de gastos ni la deuda. Se puede hacer sin culpa si lo quieres."
    if left >= f.monthly_expenses * CUSHION_MONTHS:
        return "cabe, aunque baja tu reserva."
    return "te alcanza, pero te deja sin un colchón de 3 meses de gastos."


def _limits(f: Figures) -> list[str]:
    lines = ["Solo cuentan los movimientos confirmados."]
    if not f.complete:
        first = f.data.first_day
        start = f" (empiezan el {first.day} de {month_name(first)})" if first else ""
        lines.append(
            f"No hay ningún mes completo de registros{start}: no se sabe qué es lo usual, cuánto te sobra al mes ni si "
            "algo subió o bajó."
        )
    elif len(f.complete) < 3:
        lines.append(f"Hay solo {count_months(len(f.complete))}: las comparaciones son poco firmes.")
    loose = next((item.spent for item in f.categories if item.name == UNCATEGORIZED), ZERO)
    if loose and loose >= f.expenses * Decimal("0.1"):
        lines.append(f"El {percent(loose, f.expenses)} del gasto del mes ({cop(loose)}) está sin categoría.")
    missing = [move for move in f.data.moves if move.amount is None and move.kind != "payment"]
    if missing:
        dollars = sum((move.original for move in missing), ZERO)
        lines.append(f"Sin TRM y fuera de los totales: {len(missing)} movimientos en dólares por {usd(dollars)}.")
    for name, balance in f.unvalued.items():
        lines.append(f"El saldo de {_label(name)} ({usd(balance)}) no está en los totales: falta la TRM.")
    if f.crypto_usd and not f.data.crypto_rate:
        lines.append(f"La cripto ({usd(f.crypto_usd)}) no se pudo pasar a pesos: falta la TRM.")
    unpriced = sum(1 for row in f.data.crypto if row["value_usd"] is None)
    if unpriced:
        lines.append(f"{unpriced} criptoactivos no tienen precio y no suman.")
    if f.data.truncated:
        lines.append("Hay más movimientos de los que se pudieron leer: los promedios están incompletos.")
    return lines
