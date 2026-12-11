import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from langfuse import get_client, observe, propagate_attributes

from app import models
from app.db import get_db
from app.deps import get_current_user
from app.schemas import AiAskRequest, AiAskResponse
from app.services.chunking import mask_pii
from app.services.generate import generate_answer
from app.services.query import normalize_support_query
from app.services.retrieval import retrieve


logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai", tags=["ai"])

MAX_DISTANCE = 0.65  # Tune with the retrieval and answer-quality evaluation sets.
ABSTENTION_MESSAGE = (
    "I couldn't find enough information in the available knowledge base to answer "
    "your question. Please try rephrasing your question or contact your support "
    "team for further assistance."
)


def _deduplicate_citation_rows(rows: list[dict]) -> list[dict]:
    """Keep one visible citation card per parent article, preserving source order."""
    unique_rows = []
    seen_parent_ids = set()

    for row_index, row in enumerate(rows):
        parent_id = row.get("parent_id")
        if parent_id is None:
            # Keep rows without a stable parent ID distinct rather than dropping them.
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
        ticket_id = str(ticket.id)

    with propagate_attributes(
        user_id=str(current_user.id),
        session_id=ticket_id,
        metadata={
            "tenant_id": str(current_user.tenant_id),
            "user_role": current_user.role,
        },
        tags=["production", "railway"],
        trace_name="ai-helpdesk-rag-pipeline",
    ):
        # Capture a PII-masked request and the final API result on the root trace.
        get_client().update_current_span(
            input={
                "question": mask_pii(payload.question),
                "ticket_id": ticket_id,
            }
        )
        response = _answer_question(payload, db, current_user)
        get_client().update_current_span(
            output={
                "answer": mask_pii(response["answer"]),
                "citations": response["citations"],
                "similarity": response["similarity"],
                "degraded": response["degraded"],
            }
        )
        return response


def _answer_question(payload, db, current_user):
    # Use the same normalized support question for retrieval and generation.
    # This prevents a trailing instruction-override attempt from changing the
    # embedding, FTS terms, or the question sent to the LLM.
    question = normalize_support_query(payload.question)
    if not question:
        return {
            "answer": ABSTENTION_MESSAGE,
            "citations": [],
            "similarity": None,
            "degraded": False,
        }

    rows = retrieve(
        db,
        current_user,
        question=question,
        limit=5,
        max_distance=MAX_DISTANCE,
    )
    if not rows:
        return {
            "answer": ABSTENTION_MESSAGE,
            "citations": [],
            "similarity": None,
            "degraded": False,
        }

    result = generate_answer(question, rows)
    if result["abstained"]:
        return {
            "answer": ABSTENTION_MESSAGE,
            "citations": [],
            "similarity": None,
            "degraded": False,
        }

    source_indexes = result.get("source_indexes")
    if source_indexes is None:
        # Backwards-compatible behaviour for injected/test generators that do
        # not yet return source indexes.
        citation_rows = rows
    else:
        citation_rows = [
            rows[index]
            for index in source_indexes
            if isinstance(index, int) and 0 <= index < len(rows)
        ]

    # One KB article can contribute multiple chunks. Show it only once in the
    # citation panel while preserving the first (highest-ranked) cited chunk.
    citation_rows = _deduplicate_citation_rows(citation_rows)

    if not citation_rows:
        logger.warning("AI generation returned no valid source rows; abstaining.")
        return {
            "answer": ABSTENTION_MESSAGE,
            "citations": [],
            "similarity": None,
            "degraded": False,
        }

    distances = [
        row["distance"]
        for row in citation_rows
        if row.get("distance") is not None
    ]

    return {
        "answer": result["text"],
        "citations": [
            {
                "parent_type": row["parent_type"],
                "parent_id": str(row["parent_id"]),
                "title": row.get("title"),
                "chunk_index": row["chunk_index"],
            }
            for row in citation_rows
        ],
        "similarity": round(1 - min(distances), 3) if distances else None,
        "degraded": result["fallback"],
    }
