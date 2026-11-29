import asyncio
import contextlib
import logging
import threading

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from dependencies import require_role
from database import get_db
from models import User
from schemas import AskEvaluateIn, AskIn, AskLibrarianOut, AskOut
from services.ask_evaluation import (
    AskEvaluationForbidden,
    ask_evaluation_service,
)
from services.repository_qa import (
    RepositoryQAError,
    RepositoryQAInternalError,
    RepositoryQAInvalidQuery,
    repository_qa_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/search", tags=["Repository Search"])

ASK_PATH = "/search/ask"


def _error_response(error: RepositoryQAError) -> JSONResponse:
    headers = {}
    if error.retry_after_seconds is not None:
        headers["Retry-After"] = str(error.retry_after_seconds)
    return JSONResponse(
        status_code=error.status_code,
        content=error.to_payload(),
        headers=headers or None,
    )


def ask_validation_error_handler(request: Request, exc: RequestValidationError):
    """Keep Ask's 422 in the shared error shape without changing other routes."""
    if request.url.path == ASK_PATH:
        return _error_response(RepositoryQAInvalidQuery())
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


@router.post("/ask")
async def ask_repository(
    payload: AskIn,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    """Cited repository answers with bounded, request-local topic context."""
    try:
        result = await repository_qa_service.ask(
            payload.query, payload.college_id, payload.year,
            current_user.id, db,
            context=[turn.model_dump() for turn in payload.context],
            user_role=current_user.role.value,
        )
        if current_user.role.value == "librarian":
            # Librarian responses may carry eval_token/eval_available.
            return AskLibrarianOut.model_validate(result)
        # Students get the unchanged Ask shape and never any eval fields.
        return AskOut.model_validate(result)
    except RepositoryQAError as error:
        logger.warning("Repository Q&A error (reason=%s)", error.reason)
        return _error_response(error)
    except Exception:
        # Never expose stack traces or provider details to the caller.
        logger.error("Repository Q&A internal error (reason=internal_error)")
        return _error_response(RepositoryQAInternalError())


@router.post("/ask/evaluate")
async def evaluate_ask(
    payload: AskEvaluateIn,
    request: Request,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    """Librarian-only AI evaluation of a previously answered Ask response."""
    if current_user.role.value != "librarian":
        return _error_response(AskEvaluationForbidden())

    # The judge runs in a worker thread, so a disconnect is surfaced to it via
    # a thread-safe flag polled between judge calls. Without this an abandoned
    # browser request would keep spending the shared Groq budget.
    disconnected = threading.Event()

    async def _watch_disconnect() -> None:
        try:
            while not disconnected.is_set():
                if await request.is_disconnected():
                    disconnected.set()
                    return
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            pass

    watcher = asyncio.create_task(_watch_disconnect())
    try:
        return await ask_evaluation_service.evaluate(
            payload.eval_token, current_user.id, db,
            disconnected=disconnected.is_set,
        )
    except RepositoryQAError as error:
        logger.warning("Ask evaluation error (reason=%s)", error.reason)
        return _error_response(error)
    except Exception:
        logger.error("Ask evaluation internal error (reason=internal_error)")
        return _error_response(RepositoryQAInternalError())
    finally:
        disconnected.set()
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
