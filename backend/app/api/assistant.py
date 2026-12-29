from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool

from app.core.config import Settings, get_settings
from app.schemas.assistant import AnswerOut, AskIn
from app.services import assistant

router = APIRouter(prefix="/assistant", tags=["assistant"])


@router.post("/ask", response_model=AnswerOut)
async def ask(body: AskIn, settings: Settings = Depends(get_settings)) -> AnswerOut:
    """Answer a question about the finances. The model runs on this machine and can only read."""
    history = [turn.model_dump() for turn in body.history]
    answer = await run_in_threadpool(assistant.ask, settings, body.question, history)
    return AnswerOut(answer=answer.answer, sql=answer.sql, rows=answer.rows)
