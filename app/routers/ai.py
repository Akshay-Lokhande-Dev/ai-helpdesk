import logging
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from langfuse import get_client, observe, propagate_attributes

from app import models
from app.db import get_db
from app.deps import get_current_user
from app.schemas import (
    AiAskRequest,
    AiAskResponse,
    AiFeedbackRequest,
    AiFeedbackResponse,
)
from app.services.chunking import mask_pii
from app.services.generate import LLM_MODEL, generate_answer
from app.services.query import normalize_support_query
from app.services.retrieval import retrieve


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai", tags=["ai"])

MAX_DISTANCE = 0.65
ABSTENTION_MESSAGE = (
    "I couldn't find enough information in the available knowledge base to answer "
    "your question. Please try rephrasing your question or contact your support "
    "team for further assistance."
)


def _safe_update_span(langfuse_client, **kwargs) -> None:
    """Observability failures must never turn a valid support response into a 500."""
    try:
        langfuse_client.update_current_span(**kwargs)
    except Exception:
        logger.exception("Could not update Langfuse AI request span.")


def _persist_request_log(
    db,
    *,
    request_id,
    tenant_id,
    user_id,
    ticket_id,
    trace_id,
    status,
    degraded=False,
    abstained=False,
    citations_valid=False,
    latency_ms=None,
    retrieval_latency_ms=None,
    generation_latency_ms=None,
    token_usage=None,
    error_type=None,
) -> bool:
    try:
        usage = token_usage or {}
        db.add(
            models.AiRequestLog(
                id=request_id,
                tenant_id=uuid.UUID(str(tenant_id)),
                user_id=uuid.UUID(str(user_id)),
                ticket_id=uuid.UUID(str(ticket_id)) if ticket_id else None,
                trace_id=trace_id,
                status=status,
                degraded=degraded,
                abstained=abstained,
                citations_valid=citations_valid,
                model=LLM_MODEL,
                latency_ms=latency_ms,
                retrieval_latency_ms=retrieval_latency_ms,
                generation_latency_ms=generation_latency_ms,
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
                total_tokens=usage.get("total_tokens"),
                error_type=error_type,
            )
        )
        db.commit()
        return True
    except Exception:
        db.rollback()
        logger.exception("Could not persist AI request telemetry.")
        return False


def _build_answer_payload(
    answer,
    citations,
    similarity,
    degraded,
    retrieval_latency_ms,
    generation_latency_ms,
    token_usage=None,
    abstained=False,
    citations_valid=False,
):
    return {
        "answer": answer,
        "citations": citations,
        "similarity": similarity,
        "degraded": degraded,
        "abstained": abstained,
        "citations_valid": citations_valid,
        "_retrieval_latency_ms": retrieval_latency_ms,
        "_generation_latency_ms": generation_latency_ms,
        "_token_usage": token_usage,
    }


def _deduplicate_citation_rows(rows: list[dict]) -> list[dict]:
    """Keep one visible citation card per parent article, preserving source order."""
    unique_rows = []
    seen_parent_ids = set()

    for row_index, row in enumerate(rows):
        parent_id = row.get("parent_id")
        if parent_id is None:
            key = ("row", row_index)
        else:
            key = (row.get("parent_type"), str(parent_id))

        if key in seen_parent_ids:
            continue

        seen_parent_ids.add(key)
        unique_rows.append(row)

    return unique_rows


@router.post("/ask", response_model=AiAskResponse)
@observe(
    name="ai-helpdesk-rag-pipeline",
    as_type="span",
    capture_input=False,
    capture_output=False,
)
def ai_ask(
    payload: AiAskRequest,
    db=Depends(get_db),
    current_user=Depends(get_current_user),
):
    request_started = time.perf_counter()
    request_id = uuid.uuid4()

    # Only associate a supplied ticket when it belongs to this tenant and
    # is visible to the authenticated end user.
    ticket_id = None
    if payload.ticket_id is not None:
        ticket = db.scalar(
            select(models.Ticket).where(
                models.Ticket.id == payload.ticket_id,
                models.Ticket.tenant_id == current_user.tenant_id,
            )
        )
        if ticket is None or (
            current_user.role == "end_user" and ticket.caller_id != current_user.id
        ):
            raise HTTPException(status_code=404, detail="Ticket not found")
        ticket_id = ticket.id

    langfuse_client = get_client()
    trace_id = langfuse_client.get_current_trace_id()

    with propagate_attributes(
        user_id=str(current_user.id),
        session_id=str(ticket_id) if ticket_id else None,
        metadata={
            "request_id": str(request_id),
            "tenant_id": str(current_user.tenant_id),
            "user_role": current_user.role,
        },
        tags=["production", "railway", "ai-helpdesk"],
        trace_name="ai-helpdesk-rag-pipeline",
    ):
        _safe_update_span(
            langfuse_client,
            input={
                "request_id": str(request_id),
                "question": mask_pii(payload.question),
                "ticket_id": str(ticket_id) if ticket_id else None,
            },
        )

        try:
            response = _answer_question(payload, db, current_user)
        except Exception as exc:
            latency_ms = round((time.perf_counter() - request_started) * 1000, 2)
            _persist_request_log(
                db,
                request_id=request_id,
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                ticket_id=ticket_id,
                trace_id=trace_id,
                status="failed",
                latency_ms=latency_ms,
                error_type=type(exc).__name__,
            )
            _safe_update_span(
                langfuse_client,
                level="ERROR",
                status_message=type(exc).__name__,
                metadata={
                    "request_id": str(request_id),
                    "request_status": "failed",
                    "error_type": type(exc).__name__,
                    "latency_ms": latency_ms,
                },
            )
            raise

        latency_ms = round((time.perf_counter() - request_started) * 1000, 2)
        retrieval_latency_ms = response.pop("_retrieval_latency_ms", None)
        generation_latency_ms = response.pop("_generation_latency_ms", None)
        token_usage = response.pop("_token_usage", None)
        request_status = (
            "degraded" if response["degraded"]
            else "abstained" if response["abstained"]
            else "completed"
        )

        feedback_enabled = _persist_request_log(
            db,
            request_id=request_id,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            ticket_id=ticket_id,
            trace_id=trace_id,
            status=request_status,
            degraded=response["degraded"],
            abstained=response["abstained"],
            citations_valid=response["citations_valid"],
            latency_ms=latency_ms,
            retrieval_latency_ms=retrieval_latency_ms,
            generation_latency_ms=generation_latency_ms,
            token_usage=token_usage,
        )

        response.update(
            {
                "request_id": request_id,
                "trace_id": trace_id,
                "latency_ms": latency_ms,
                "retrieval_latency_ms": retrieval_latency_ms,
                "generation_latency_ms": generation_latency_ms,
                "token_usage": token_usage,
                "feedback_enabled": feedback_enabled,
            }
        )

        _safe_update_span(
            langfuse_client,
            output={
                "request_id": str(request_id),
                "answer": mask_pii(response["answer"]),
                "citations": response["citations"],
                "citations_valid": bool(response["citations"]),
                "similarity": response["similarity"],
                "degraded": response["degraded"],
                "abstained": response["abstained"],
                "citations_valid": response["citations_valid"],
                "token_usage": token_usage,
            },
            metadata={
                "request_status": request_status,
                "latency_ms": latency_ms,
                "retrieval_latency_ms": retrieval_latency_ms,
                "generation_latency_ms": generation_latency_ms,
                "feedback_enabled": feedback_enabled,
            },
        )

        if response["degraded"]:
            _safe_update_span(
                langfuse_client,
                level="WARNING",
                status_message="A degraded retrieval fallback was returned.",
            )

        return response


def _answer_question(payload, db, current_user):
    question = normalize_support_query(payload.question)
    if not question:
        return _build_answer_payload(
            ABSTENTION_MESSAGE, [], None, False, 0.0, 0.0,
            abstained=True,
        )

    retrieval_started = time.perf_counter()
    rows = retrieve(
        db,
        current_user,
        question=question,
        limit=5,
        max_distance=MAX_DISTANCE,
    )
    retrieval_latency_ms = round((time.perf_counter() - retrieval_started) * 1000, 2)

    if not rows:
        return _build_answer_payload(
            ABSTENTION_MESSAGE, [], None, False, retrieval_latency_ms, 0.0,
            abstained=True,
        )

    generation_started = time.perf_counter()
    result = generate_answer(question, rows)
    generation_latency_ms = round((time.perf_counter() - generation_started) * 1000, 2)
    token_usage = result.get("token_usage")

    if result["abstained"]:
        return _build_answer_payload(
            ABSTENTION_MESSAGE,
            [],
            None,
            False,
            retrieval_latency_ms,
            generation_latency_ms,
            token_usage,
            abstained=True,
            citations_valid=bool(result.get("citations_valid")),
        )

    source_indexes = result.get("source_indexes")
    if source_indexes is None:
        citation_rows = rows
    else:
        citation_rows = [
            rows[index]
            for index in source_indexes
            if isinstance(index, int) and 0 <= index < len(rows)
        ]

    citation_rows = _deduplicate_citation_rows(citation_rows)

    if not citation_rows:
        logger.warning("AI generation returned no valid source rows; abstaining.")
        return _build_answer_payload(
            ABSTENTION_MESSAGE,
            [],
            None,
            False,
            retrieval_latency_ms,
            generation_latency_ms,
            token_usage,
            abstained=True,
            citations_valid=False,
        )

    distances = [
        row["distance"]
        for row in citation_rows
        if row.get("distance") is not None
    ]

    citations = [
        {
            "parent_type": row["parent_type"],
            "parent_id": str(row["parent_id"]),
            "title": row.get("title"),
            "chunk_index": row["chunk_index"],
        }
        for row in citation_rows
    ]

    return _build_answer_payload(
        result["text"],
        citations,
        round(1 - min(distances), 3) if distances else None,
        result["fallback"],
        retrieval_latency_ms,
        generation_latency_ms,
        token_usage,
        abstained=False,
        citations_valid=bool(result.get("citations_valid", citations)),
    )


@router.post("/feedback", response_model=AiFeedbackResponse)
def submit_ai_feedback(
    payload: AiFeedbackRequest,
    db=Depends(get_db),
    current_user=Depends(get_current_user),
):
    # A user can only rate a request that was generated by that same account
    # inside the same tenant. Never trust a trace ID supplied by the browser.
    request_log = db.scalar(
        select(models.AiRequestLog).where(
            models.AiRequestLog.id == payload.request_id,
            models.AiRequestLog.tenant_id == uuid.UUID(str(current_user.tenant_id)),
            models.AiRequestLog.user_id == uuid.UUID(str(current_user.id)),
        )
    )
    if request_log is None:
        raise HTTPException(status_code=404, detail="AI response not found")

    existing_feedback = db.scalar(
        select(models.AiResponseFeedback).where(
            models.AiResponseFeedback.request_id == payload.request_id,
            models.AiResponseFeedback.user_id == uuid.UUID(str(current_user.id)),
        )
    )
    if existing_feedback is not None:
        raise HTTPException(status_code=409, detail="Feedback has already been submitted")

    feedback = models.AiResponseFeedback(
        request_id=payload.request_id,
        tenant_id=uuid.UUID(str(current_user.tenant_id)),
        user_id=uuid.UUID(str(current_user.id)),
        rating=payload.rating,
        comment=payload.comment or None,
    )
    db.add(feedback)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Feedback has already been submitted",
        )

    langfuse_recorded = False
    if request_log.trace_id:
        try:
            get_client().create_score(
                name="user-feedback",
                value=1.0 if payload.rating == "helpful" else 0.0,
                trace_id=request_log.trace_id,
                data_type="BOOLEAN",
                comment=payload.comment or payload.rating.replace("_", " ").title(),
                score_id=f"ai-feedback-{payload.request_id}",
            )
            langfuse_recorded = True
        except Exception:
            # Feedback is still safely stored in our own database.
            logger.exception("Feedback saved locally but Langfuse scoring failed.")

    return {
        "request_id": payload.request_id,
        "rating": payload.rating,
        "recorded": True,
        "langfuse_recorded": langfuse_recorded,
    }
