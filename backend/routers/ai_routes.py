from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import logging

from database import get_db
from dependencies import require_role
from models import Research, StatusEnum, User
from schemas import AnalysisOut, ImradOut, ImradSectionsOut, RefineIn
from services.rag import rag_service
from services.repository_qa import RepositoryQAError, RepositoryQAInternalError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai", tags=["AI Analysis"])


async def _get_research_or_404(research_id: int, db: AsyncSession) -> Research:
    result = await db.execute(select(Research).where(Research.id == research_id))
    research = result.scalar_one_or_none()
    if not research:
        raise HTTPException(status_code=404, detail="Research not found")
    return research


def _require_approved_for_imrad(research: Research) -> None:
    """Never generate an IMRaD summary for pending or returned papers."""
    if research.status != StatusEnum.approved:
        raise HTTPException(
            status_code=404,
            detail="IMRaD summary is only available for approved papers.",
        )


def _analysis_error_response(error: RepositoryQAError) -> JSONResponse:
    """Shared typed error shape used by Ask, with Retry-After when present."""
    headers = {}
    if error.retry_after_seconds is not None:
        headers["Retry-After"] = str(error.retry_after_seconds)
    return JSONResponse(
        status_code=error.status_code,
        content=error.to_payload(),
        headers=headers or None,
    )


@router.post("/{research_id}/similarity", response_model=AnalysisOut)
async def analyze_similarity(
    research_id: int,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    research = await _get_research_or_404(research_id, db)
    query = f"{research.title} {research.abstract or ''}"
    return await rag_service.get_similar_studies(query, research_id, db)


@router.post("/{research_id}/summary", response_model=AnalysisOut)
async def analyze_summary(
    research_id: int,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    research = await _get_research_or_404(research_id, db)
    query = f"{research.title} {research.abstract or ''}"
    return await rag_service.get_summary(query, research_id, db)


@router.post("/{research_id}/gaps", response_model=AnalysisOut)
async def analyze_gaps(
    research_id: int,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    research = await _get_research_or_404(research_id, db)
    query = f"{research.title} {research.abstract or ''}"
    return await rag_service.get_research_gaps(query, research_id, db)


@router.get("/{research_id}/imrad", response_model=ImradOut)
async def get_imrad_summary(
    research_id: int,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    """Approved paper only: saved IMRaD if present, else generate once."""
    research = await _get_research_or_404(research_id, db)
    _require_approved_for_imrad(research)
    try:
        summary = await rag_service.get_imrad_summary(research, db)
    except RepositoryQAError as error:
        logger.warning("IMRaD summary error (reason=%s)", error.reason)
        return _analysis_error_response(error)
    except Exception:
        # Never expose provider text, keys or stack traces.
        logger.error("IMRaD summary internal error (reason=internal_error)")
        return _analysis_error_response(RepositoryQAInternalError())
    return ImradOut(
        status="ready",
        cached=summary["cached"],
        imrad=ImradSectionsOut(**summary["sections"]),
        generated_at=summary["generated_at"],
    )


@router.post("/{research_id}/imrad", response_model=AnalysisOut)
async def analyze_imrad(
    research_id: int,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    """Legacy shape over the same cached IMRaD generation path as GET."""
    research = await _get_research_or_404(research_id, db)
    _require_approved_for_imrad(research)
    try:
        return await rag_service.get_imrad(research, db)
    except RepositoryQAError as error:
        logger.warning("IMRaD summary error (reason=%s)", error.reason)
        return _analysis_error_response(error)
    except Exception:
        logger.error("IMRaD summary internal error (reason=internal_error)")
        return _analysis_error_response(RepositoryQAInternalError())


@router.post("/{research_id}/refine", response_model=AnalysisOut)
async def refine_analysis(
    research_id: int,
    payload: RefineIn,
    current_user: User = Depends(require_role("student", "librarian")),
    db: AsyncSession = Depends(get_db),
):
    research = await _get_research_or_404(research_id, db)
    refined = f"{research.title} {research.abstract or ''} User focus: {payload.query}"
    return await rag_service.refine(refined, payload.target, research_id, db)
