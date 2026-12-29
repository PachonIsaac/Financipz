from typing import Literal

from pydantic import Field

from app.schemas.common import Input, Output


class TurnIn(Input):
    role: Literal["user", "assistant"]
    # An answer of the assistant comes back here whole; the service uses only what fits.
    content: str = Field(max_length=4000)


class AskIn(Input):
    question: str = Field(min_length=1, max_length=600)
    # The previous turns, so a follow-up ("¿y el mes pasado?") makes sense. Only the last few are used.
    history: list[TurnIn] = Field(default_factory=list, max_length=12)


class AnswerOut(Output):
    answer: str
    # The query that produced the answer, so it can be checked. None when no query was needed.
    sql: str | None
    rows: int
