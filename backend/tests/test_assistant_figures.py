from decimal import Decimal

import pytest

from app.services.assistant_figures import amounts, read, unsupported


@pytest.mark.parametrize(
    ("text", "unit", "value"),
    [
        ("$1.234.567", "COP", "1234567"),
        ("-$450.000", "COP", "450000"),
        ("1,2 millones", "COP", "1200000"),
        ("1.2 millones de pesos", "COP", "1200000"),
        ("$1,5M", "COP", "1500000"),
        ("800 mil", "COP", "800000"),
        ("$50k", "COP", "50000"),
        ("casi un millón", "COP", "1000000"),
        ("3 palos", "COP", "3000000"),
        ("200 lucas", "COP", "200000"),
        ("2.500.000", "COP", "2500000"),
        ("US$1.234,56", "USD", "1234.56"),
        ("US$1,234.56", "USD", "1234.56"),
        ("1200 dólares", "USD", "1200"),
        ("20 USDT", "USD", "20"),
        ("35%", "%", "35"),
        ("12,5 por ciento", "%", "12.5"),
    ],
)
def test_it_reads_figures_as_people_write_them(text, unit, value):
    [figure] = read(f"Son {text}, más o menos.")

    assert (figure.unit, figure.value) == (unit, Decimal(value))


def test_counts_dates_and_months_are_not_figures():
    assert read("El 15 de diciembre de 2026 llevas 27 compras y 8,4 meses de gastos.") == []
    assert amounts("¿me alcanza en 12 meses?") == []


GIVEN = "Restaurantes: $1.350.100, 23% del gasto. Sobran $3.875.528 al mes. Cripto US$3.890,00."


@pytest.mark.parametrize(
    "answer",
    [
        "Restaurantes va en $1.350.100, el 23%.",
        "Restaurantes va en 1,35 millones, casi $1,4 millones.",
        "Te sobran unos $3,9 millones al mes, unos $46,5 millones al año.",
        "Entre las dos cosas son $5.225.628: $1.350.100 y $3.875.528.",
        "Tienes US$3.890 en cripto.",
        "No hay ninguna cifra.",
    ],
)
def test_figures_that_come_from_the_data_are_accepted(answer):
    assert unsupported(answer, GIVEN, "¿cómo voy?") == []


@pytest.mark.parametrize(
    ("answer", "wrong"),
    [
        ("Ahorrarías $900.000 al mes.", "$900.000"),
        ("El interés es del 28% anual.", "28%"),
        ("Recuperas casi un millón.", "un millón"),
        # The right number in the wrong currency.
        ("Tienes US$1.350.100.", "US$1.350.100"),
        ("Tienes $3.890.000 en cripto.", "$3.890.000"),
    ],
)
def test_figures_without_support_are_found(answer, wrong):
    assert [answer[f.start : f.end].strip() for f in unsupported(answer, GIVEN, "¿cómo voy?")] == [wrong]


def test_the_amount_of_the_question_and_what_follows_from_it_are_accepted():
    question = "¿puedo comprar un celular de 3 millones?"
    answer = "Un celular de $3.000.000 te deja $875.528 este mes. A 12 cuotas son $250.000 cada una."

    assert unsupported(answer, GIVEN, question) == []
    assert len(unsupported(answer, GIVEN, "¿cómo voy?")) == 3
