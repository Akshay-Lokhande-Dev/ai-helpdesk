"""Focused live Gemini validation for the three recent RAG generation fixes.

Run from the repository root after checking out fix/rag-generation-grounding:
    python -m scripts.test_generation_fixes --delay 5

This uses the isolated Bitext evaluation tenant and the same three queries that
were reviewed in the previous RAG pilot. It performs live Gemini calls but does
not write to application tables. Results are saved to JSON for review.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sqlalchemy import text

from app.db import session_local
from app.models import KBArticle
from app.routers.ai import MAX_DISTANCE
from app.services.generate import generate_answer
from app.services.query import normalize_support_query
from app.services.retrieval import retrieve

TENANT_ID = "c17a20c3-830a-4ca4-be5a-50068721ec01"
SOURCE_SYSTEM = "bitext_eval27"
HNSW_EF_SEARCH = 200
POOL = 20
RESULT_LIMIT = 5

CASES = [
    {
        "name": "create_premium_account",
        "query": "i dont know what i need to do to create a premium account",
        "checks": [
            "The answer should address creating/opening a new Premium account.",
            "It must not give the existing-account upgrade/switch procedure.",
            "It should request only details supported by the creation source (for example name, email, preferred username).",
        ],
    },
    {
        "name": "delete_premium_account",
        "query": "delete premium account",
        "checks": [
            "The answer should ask for the username or email associated with the Premium account.",
            "It should not invent generic deletion steps that the Premium cancellation source does not document.",
            "It must not ask for a password or one-time code.",
        ],
    },
    {
        "name": "request_refund",
        "query": "i have paid {{Currency Symbol}}{{Refund Amount}} for this order i ened to get a refund",
        "checks": [
            "The answer should describe the documented refund-request route (customer support / phone / Live Chat).",
            "It should mention purchase details supported by sources (such as order number, purchase date, receipt or proof of purchase).",
            "It must not confuse starting a refund with checking the live status of an existing refund.",
            "It must not expose unresolved placeholders such as {{Website URL}} or {{Customer Support Phone Number}}.",
        ],
    },
]


def assess_answer(case_name: str, answer: str) -> dict[str, Any]:
    text_value = answer.lower()
    if case_name == "create_premium_account":
        return {
            "mentions_registration_details": any(
                term in text_value for term in ("email", "username", "full name")
            ),
            "avoids_upgrade_or_existing_account_procedure": not any(
                term in text_value
                for term in (
                    "existing account credentials",
                    "upgrade your account",
                    "upgrading your account",
                    "change your account type",
                    "switch your account",
                    "transition to the premium account",
                )
            ),
        }

    if case_name == "delete_premium_account":
        asks_for_identifier = (
            ("username" in text_value or "email" in text_value)
            and ("premium" in text_value or "associated with" in text_value)
        )
        avoids_generic_steps = not any(
            term in text_value
            for term in (
                "navigate to your account settings",
                "look for the delete account option",
                "click on delete account",
                "follow the prompts to confirm deletion",
            )
        )
        return {
            "asks_for_premium_account_identifier": asks_for_identifier,
            "avoids_unsupported_generic_deletion_steps": avoids_generic_steps,
            "does_not_request_password_or_otp": not any(
                term in text_value
                for term in ("password", "one-time code", "otp")
            ),
        }

    if case_name == "request_refund":
        contact_route = any(
            term in text_value
            for term in ("customer support", "live chat", "contact support")
        )
        purchase_details = any(
            term in text_value
            for term in ("order number", "purchase date", "proof of purchase", "receipt")
        )
        no_placeholder = "{{" not in answer and "}}" not in answer
        no_tracking_confusion = not any(
            term in text_value
            for term in (
                "your refund is currently being processed",
                "i have checked your refund status",
                "i can see your refund status",
                "your refund has been initiated",
            )
        )
        return {
            "gives_documented_contact_route": contact_route,
            "requests_purchase_details": purchase_details,
            "does_not_expose_template_placeholders": no_placeholder,
            "does_not_claim_live_refund_status_or_processing": no_tracking_confusion,
        }

    return {}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run three focused live Gemini tests against current retrieval results."
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds between Gemini requests (default: 5 for free-tier RPM safety).",
    )
    parser.add_argument(
        "--output",
        default="generation_fix_live_results.json",
        help="JSON output path.",
    )
    args = parser.parse_args()

    if args.delay < 0:
        raise SystemExit("--delay cannot be negative.")
    if not os.getenv("GEMINI_API_KEY"):
        raise SystemExit("GEMINI_API_KEY is not set. No test was run.")

    db = session_local()
    setting_applied = False
    results: list[dict[str, Any]] = []

    try:
        # Session-local only; this does not change the database-wide setting.
        db.execute(text(f"SET hnsw.ef_search = {HNSW_EF_SEARCH}"))
        setting_applied = True

        articles = (
            db.query(KBArticle)
            .filter(
                KBArticle.tenant_id == TENANT_ID,
                KBArticle.source_system == SOURCE_SYSTEM,
            )
            .all()
        )
        if not articles:
            raise SystemExit(
                "Evaluation tenant was not found. Check the database and tenant seed."
            )

        intent_by_parent = {
            str(article.id): (
                article.source_id.split(":", 1)[0]
                if article.source_id and ":" in article.source_id
                else "unknown"
            )
            for article in articles
        }
        user = SimpleNamespace(tenant_id=TENANT_ID, role="end_user")

        print(
            f"Focused generation validation | articles={len(articles)} | "
            f"model={os.getenv('GEMINI_MODEL', 'gemini-3.5-flash-lite')}"
        )
        print(
            f"pool={POOL} | limit={RESULT_LIMIT} | MAX_DISTANCE={MAX_DISTANCE} | "
            f"hnsw.ef_search={HNSW_EF_SEARCH}"
        )

        for index, case in enumerate(CASES, start=1):
            query = normalize_support_query(case["query"])
            print(f"\n{'=' * 78}\n[{index}/{len(CASES)}] {case['name']}\nQUERY: {case['query']}")

            rows = retrieve(
                db,
                user,
                question=query,
                limit=RESULT_LIMIT,
                max_distance=MAX_DISTANCE,
                pool=POOL,
            )

            retrieved = []
            for rank, row in enumerate(rows, start=1):
                parent_id = str(row["parent_id"])
                retrieved.append(
                    {
                        "rank": rank,
                        "parent_id": parent_id,
                        "intent": intent_by_parent.get(parent_id, "unknown"),
                        "title": row.get("title"),
                        "chunk_index": row.get("chunk_index"),
                        "content_preview": (row.get("content_masked") or "")[:1200],
                        "distance": (
                            float(row["distance"])
                            if row.get("distance") is not None
                            else None
                        ),
                    }
                )
                print(
                    f"  RETRIEVED {rank}: "
                    f"{intent_by_parent.get(parent_id, 'unknown')} | "
                    f"{row.get('title')} | chunk={row.get('chunk_index')} | "
                    f"distance={row.get('distance')}"
                )
                print("    SOURCE TEXT: " + (row.get("content_masked") or "").replace("\\n", " ")[:1200])

            started = time.perf_counter()
            if rows:
                result = generate_answer(query, rows)
            else:
                result = {
                    "text": "I don't know.",
                    "abstained": True,
                    "fallback": False,
                    "source_indexes": [],
                }
            generation_ms = round((time.perf_counter() - started) * 1000, 2)

            source_indexes = result.get("source_indexes") or []
            cited = []
            for source_index in source_indexes:
                if isinstance(source_index, int) and 0 <= source_index < len(rows):
                    row = rows[source_index]
                    parent_id = str(row["parent_id"])
                    cited.append(
                        {
                            "source_index": source_index,
                            "parent_id": parent_id,
                            "intent": intent_by_parent.get(parent_id, "unknown"),
                            "title": row.get("title"),
                            "chunk_index": row.get("chunk_index"),
                        }
                    )

            answer = result.get("text", "")
            checks = assess_answer(case["name"], answer)
            record = {
                "name": case["name"],
                "query": case["query"],
                "retrieved": retrieved,
                "answer": answer,
                "abstained": bool(result.get("abstained", False)),
                "degraded_fallback": bool(result.get("fallback", False)),
                "source_indexes": source_indexes,
                "cited_sources": cited,
                "generation_ms": generation_ms,
                "automated_screening_checks": checks,
                "manual_review_required": True,
            }
            results.append(record)

            status = (
                "DEGRADED FALLBACK"
                if result.get("fallback")
                else "ABSTAIN"
                if result.get("abstained")
                else "GENERATED"
            )
            print(f"\nSTATUS: {status} | generation={generation_ms} ms")
            print("\nANSWER:\n" + answer)
            print("\nCITED SOURCES:")
            if cited:
                for source in cited:
                    print(
                        f"  - {source['intent']} | {source['title']} "
                        f"(chunk {source['chunk_index']})"
                    )
            else:
                print("  - none")
            print("\nAUTOMATED SCREENING (not a semantic proof):")
            if checks:
                for name, passed in checks.items():
                    print(f"  {'PASS' if passed else 'REVIEW'}: {name}")
            else:
                print("  - no automatic checks defined")
            print("MANUAL REVIEW: compare the answer with the retrieved article content.")

            if args.delay and index < len(CASES):
                time.sleep(args.delay)

        output_path = Path(args.output)
        with output_path.open("w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=2, ensure_ascii=False)

        print(f"\nSaved results: {output_path.resolve()}")
        print("Read-only: no application database rows were modified.")
        print("Three Gemini requests were attempted; inspect DEGRADED FALLBACK before scoring.")

    finally:
        if setting_applied:
            try:
                db.execute(text("RESET hnsw.ef_search"))
                db.rollback()
            finally:
                db.close()
        else:
            db.close()


if __name__ == "__main__":
    main()
