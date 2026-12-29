import pytest
from fastapi.testclient import TestClient

from app.core.auth import CurrentUser, get_current_user
from app.core.config import Settings, get_settings
from app.main import app
from app.services import assistant, assistant_currency, assistant_sql


@pytest.fixture
def client():
    settings = Settings(llm_database_url="postgresql+psycopg://x:y@localhost/db", _env_file=None)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id="u", email="me@example.test")
    assistant._recent.clear()
    yield TestClient(app)
    app.dependency_overrides.clear()


def script(monkeypatch, replies, rows=None):
    """The model answers with `replies` in order; the database returns `rows` for any checked statement."""
    sent = []
    queue = list(replies)

    def fake_chat(settings, messages, *, max_tokens):
        sent.append(messages)
        return queue.pop(0)

    def fake_run(engine, sql):
        assistant_sql.check(sql)
        return ["total"], rows if rows is not None else [["1500000"]]

    monkeypatch.setattr(assistant, "_chat", fake_chat)
    monkeypatch.setattr(assistant_sql, "run", fake_run)
    monkeypatch.setattr(assistant, "get_engine", lambda url: object())
    return sent


def test_it_writes_a_query_runs_it_and_answers(client, monkeypatch):
    sent = script(monkeypatch, ["```sql\nselect currency, sum(amount) as total from llm.transactions group by 1\n```", "Gastaste $1.500.000."])

    response = client.post("/api/v1/assistant/ask", json={"question": "¿Cuánto gasté?"})

    assert response.status_code == 200
    assert response.json() == {
        "answer": "Gastaste $1.500.000.",
        "sql": "select currency, sum(amount) as total from llm.transactions group by 1",
        "rows": 1,
    }
    # The rows reach the model as data, inside tags, together with the question.
    assert "<datos>" in sent[1][-1]["content"] and "1500000" in sent[1][-1]["content"]


def test_an_unsafe_query_is_refused_and_the_model_gets_one_more_try(client, monkeypatch):
    sent = script(
        monkeypatch,
        ["select * from public.integrations", "select count(*) as total from llm.accounts", "Tienes 1 cuenta."],
    )

    response = client.post("/api/v1/assistant/ask", json={"question": "¿Cuántas cuentas tengo?"})

    assert response.status_code == 200
    assert response.json()["sql"] == "select count(*) as total from llm.accounts"
    assert "no se permite" in sent[1][-1]["content"].lower()


def test_unsafe_queries_in_a_row_give_up_without_running_anything(client, monkeypatch):
    script(monkeypatch, ["drop table llm.accounts", "select * from public.integrations", "select pg_sleep(9)"])

    response = client.post("/api/v1/assistant/ask", json={"question": "borra todo"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "assistant_could_not_query"


MIXED = "SELECT SUM(amount) AS total_gasto FROM transactions WHERE type = 'expense'"
MIXED_RANKING = "SELECT category, SUM(amount) AS total FROM transactions GROUP BY 1 ORDER BY 2 DESC LIMIT 1"
BY_CURRENCY = "SELECT currency, SUM(amount) AS total FROM transactions WHERE type = 'expense' GROUP BY currency"
TOP_BY_CURRENCY = (
    "SELECT DISTINCT ON (currency) currency, category, SUM(amount) AS total FROM transactions "
    "GROUP BY currency, category ORDER BY currency, total DESC"
)


@pytest.mark.parametrize(
    ("mixed", "corrected", "hint"),
    [(MIXED, BY_CURRENCY, "GROUP BY"), (MIXED_RANKING, TOP_BY_CURRENCY, "DISTINCT ON (currency)")],
)
def test_a_total_that_mixes_currencies_is_sent_back_with_the_correction(client, monkeypatch, mixed, corrected, hint):
    ran = []
    sent = script(monkeypatch, [mixed, corrected, "Gastaste $1.500.000 y US$20,00."])
    run = assistant_sql.run
    monkeypatch.setattr(assistant_sql, "run", lambda engine, sql: ran.append(sql) or run(engine, sql))

    response = client.post("/api/v1/assistant/ask", json={"question": "¿Cuánto gasté este mes?"})

    assert response.status_code == 200
    assert response.json()["sql"] == corrected
    assert ran == [corrected]
    correction = sent[1][-1]["content"]
    assert "mezcla COP y USD" in correction and hint in correction


def test_a_model_that_keeps_mixing_currencies_never_gets_a_total(client, monkeypatch):
    ran = []
    script(monkeypatch, [MIXED, MIXED_RANKING, MIXED])
    monkeypatch.setattr(assistant_sql, "run", lambda engine, sql: ran.append(sql))

    response = client.post("/api/v1/assistant/ask", json={"question": "¿Cuánto gasté este mes?"})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "assistant_could_not_query"
    assert ran == []


def test_the_examples_of_the_prompt_pass_the_checks():
    examples = [line for line in assistant.SCHEMA_PROMPT.splitlines() if line.startswith("SELECT ")]

    assert len(examples) == 9
    for sql in examples:
        assistant_currency.check(assistant_sql.check(sql))


def test_a_question_that_is_not_about_the_finances_is_not_answered_with_a_query(client, monkeypatch):
    script(monkeypatch, ["NO_SQL"])

    response = client.post("/api/v1/assistant/ask", json={"question": "¿Quién ganó el mundial?"})

    assert response.status_code == 200
    assert response.json()["sql"] is None


def test_the_previous_turns_go_to_the_model(client, monkeypatch):
    sent = script(monkeypatch, ["select 1 as total from llm.accounts", "Listo."])
    history = [{"role": "user", "content": "¿Gasto de octubre?"}, {"role": "assistant", "content": "$2.000.000"}]

    client.post("/api/v1/assistant/ask", json={"question": "¿Y noviembre?", "history": history})

    assert [m["content"] for m in sent[0][1:3]] == ["¿Gasto de octubre?", "$2.000.000"]


def test_without_a_database_role_the_assistant_is_off(monkeypatch):
    app.dependency_overrides[get_settings] = lambda: Settings(llm_database_url="", _env_file=None)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(id="u", email=None)
    try:
        response = TestClient(app).post("/api/v1/assistant/ask", json={"question": "hola"})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "assistant_not_configured"


def test_the_model_being_down_is_a_clear_error(client, monkeypatch):
    def down(*args, **kwargs):
        raise assistant.httpx.ConnectError("refused")

    monkeypatch.setattr(assistant.httpx, "post", down)
    monkeypatch.setattr(assistant, "get_engine", lambda url: object())

    response = client.post("/api/v1/assistant/ask", json={"question": "hola"})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "assistant_unavailable"


def test_too_many_questions_in_a_minute_are_limited(client, monkeypatch):
    script(monkeypatch, ["NO_SQL"] * (assistant.REQUESTS_PER_MINUTE + 1))

    codes = [client.post("/api/v1/assistant/ask", json={"question": "hola"}).status_code for _ in range(assistant.REQUESTS_PER_MINUTE + 1)]

    assert codes[:-1] == [200] * assistant.REQUESTS_PER_MINUTE
    assert codes[-1] == 429


def test_an_over_long_question_is_rejected(client):
    assert client.post("/api/v1/assistant/ask", json={"question": "x" * 601}).status_code == 422
