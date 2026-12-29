"""Reading the amounts and percentages of a text, and finding the ones of an answer that have no support.

The model is told to use only the figures it was given, but it may still make one up or do its own arithmetic. An
amount in an answer is supported when it is one of the given ones (rounded as people do: "1,2 millones"), or a simple
consequence of them: a sum or difference with an amount of the question, an instalment of it, a year of a monthly
figure, or the sum or difference of two supported amounts that the answer itself gives.

This checks the figure, not what the sentence says about it.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal

NUMBER = r"\d+(?:[.,]\d+)*"
SCALES = {
    "mil millones": 10**9, "millones": 10**6, "millón": 10**6, "millon": 10**6, "palos": 10**6, "palo": 10**6,
    "m": 10**6, "mil": 1000, "k": 1000, "lucas": 1000,
}  # fmt: skip
# "Un millón" is an amount as much as "$1.000.000".
WRITTEN = {"medio": "0.5", "un": "1", "dos": "2", "tres": "3", "cuatro": "4", "cinco": "5"}
IN_WORDS = re.compile(rf"\b(?P<number>{'|'.join(WRITTEN)}) mill[oó]n(?:es)?\b", re.IGNORECASE)
MONEY = re.compile(
    rf"(?P<prefix>US\$|USD\s?|COP\s?|\$)?\s?(?P<number>{NUMBER})"
    r"(?:\s?(?P<scale>mil millones|millones|mill[oó]n|palos?|lucas|mil|[mk])\b)?"
    r"(?:\s?(?:de\s)?(?P<suffix>pesos|cop|d[oó]lares|usdt?)\b)?",
    re.IGNORECASE,
)
PERCENT = re.compile(rf"(?P<number>{NUMBER})\s?(?:%|por ciento|puntos)", re.IGNORECASE)
YEARLY = re.compile(r"\b(al|por|en un|cada) año\b|\banual(es|mente)?\b", re.IGNORECASE)
MAX_INSTALMENTS = 48


@dataclass(frozen=True)
class Figure:
    unit: str  # COP, USD or %
    value: Decimal
    slack: Decimal  # how far the real figure may be, given how much this one was rounded
    start: int
    end: int
    yearly: bool = False


def _number(written: str, scaled: bool) -> Decimal:
    """1.234.567 and 1.234,56 as they are written in Colombia, and also 1.2 millones and 1,234.56."""
    last = max(written.rfind("."), written.rfind(","))
    if last < 0:
        return Decimal(written)
    decimals = written[last + 1 :]
    mixed = "." in written and "," in written
    # "1,234 millones" has decimals; "1.234 millones" and "1.234" do not.
    grouped = len(decimals) == 3 and not (scaled and written[last] == ",")
    thousands = not mixed and (written.count(written[last]) > 1 or grouped)
    whole = re.sub(r"[.,]", "", written if thousands else written[:last])
    return Decimal(whole if thousands else f"{whole}.{decimals}")


def _slack(value: Decimal, scale: int) -> Decimal:
    """Half a unit of the last digit that was written, up to 5 %: "$1.200.000" stands for anything close to it."""
    digits = value.normalize().as_tuple()
    unit = Decimal(10) ** int(digits.exponent)
    if scale == 1 and value == value.to_integral() and unit < 1:
        unit = Decimal(1)
    return max(min(unit / 2, value * Decimal("0.05")), Decimal(1) if value >= 1000 else Decimal("0.01"))


def read(text: str) -> list[Figure]:
    """Every amount of money and percentage of the text, in order."""
    figures = []
    percents = [(match.start(), match.end()) for match in PERCENT.finditer(text)]
    for match in PERCENT.finditer(text):
        value = _number(match["number"], True)
        # The given ones have no decimals, and "casi el 70%" may stand for 69%.
        slack = Decimal("1.5") if value % 10 == 0 else Decimal("0.5")
        figures.append(Figure("%", value, slack, match.start(), match.end()))
    for match in IN_WORDS.finditer(text):
        value = Decimal(WRITTEN[match["number"].lower()]) * 10**6
        figures.append(Figure("COP", value, value * Decimal("0.03"), match.start(), match.end()))
    for match in MONEY.finditer(text):
        if any(start < match.end() and match.start() < end for start, end in percents):
            continue
        scale = SCALES.get((match["scale"] or "").lower().replace("millón", "millon"), 1)
        prefix, suffix = (match["prefix"] or "").upper().strip(), (match["suffix"] or "").lower()
        grouped = re.fullmatch(r"\d{1,3}(\.\d{3}){2,}", match["number"])
        if not (prefix or suffix or scale > 1 or grouped):
            continue
        value = _number(match["number"], scale > 1) * scale
        if value == 0:
            continue
        unit = "USD" if prefix.startswith("US") or suffix.startswith(("usd", "d")) else "COP"
        around = text[max(0, match.start() - 25) : match.end() + 25]
        yearly = bool(YEARLY.search(around))
        figures.append(Figure(unit, value, _slack(value, scale), match.start(), match.end(), yearly))
    return sorted(figures, key=lambda figure: figure.start)


def amounts(text: str) -> list[tuple[str, Decimal]]:
    """The amounts of money of a question, with their currency."""
    return [(figure.unit, figure.value) for figure in read(text) if figure.unit != "%"]


def unsupported(answer: str, given: str, question: str) -> list[Figure]:
    """The figures of the answer that neither `given` nor the question supports."""
    known = [(figure.unit, figure.value) for figure in read(given)]
    asked = [(figure.unit, figure.value) for figure in read(question)]
    derived = [
        (unit, result)
        for unit, value in asked
        if unit != "%"
        for result in (
            *(abs(value - other) for kind, other in known if kind == unit),
            *(value + other for kind, other in known if kind == unit),
            *(value / count for count in range(2, MAX_INSTALMENTS + 1)),
        )
    ]
    figures = read(answer)
    allowed = {*known, *asked, *derived}
    missing = [figure for figure in figures if not _matches(figure, allowed, known)]
    if not missing:
        return []
    cited = [figure for figure in figures if figure not in missing]
    sums = {
        (one.unit, result)
        for one in cited
        for other in cited
        if one is not other and one.unit == other.unit
        for result in (one.value + other.value, abs(one.value - other.value))
    }
    return [figure for figure in missing if not _matches(figure, sums, ())]


def _matches(figure: Figure, allowed: Iterable[tuple[str, Decimal]], monthly: Iterable[tuple[str, Decimal]]) -> bool:
    values = [value for unit, value in allowed if unit == figure.unit]
    if figure.yearly and figure.unit != "%":
        values += [value * 12 for unit, value in monthly if unit == figure.unit]
    return any(abs(figure.value - value) <= figure.slack for value in values)
