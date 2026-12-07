"""End-to-end /ai/ask API validation against the real evaluation KB and Gemini.

Run from the repository root:
    python -m scripts.test_ai_api_e2e --delay 5

This uses FastAPI TestClient and the real database/Gemini generation path.
Only the authentication dependency is overridden with an evaluation-tenant
principal; authentication itself is covered by tests/test_ai_api.py. The script
does not create or modify application database rows.
"""

from __future__ import annotations

import argparse
import os
import time
import uuid
from typing import Any

from fastapi.testclient import TestClient

from app.deps import get_current_user
from app.main import app

TENANT_ID = uuid.UUID("c17a20c3-830a-4ca4-be5a-50068721ec01")

CASES = [
    {
        "name": "create_premium_account",
        "question": "i dont know what i need to do to create a premium account",
        "checks": {
            "mentions_full_name_email_username": lambda answer: all(
                term in answer.lower()
                for term in ("full name", "email", "username")
            ),
            "does_not_give_upgrade_procedure": lambda answer: not any(
                term in answer.lower()
                for term in ("upgrade your account", "existing account credentials")
            ),
        },
    },
    {
        "name": "delete_premium_account",
        "question": "delete premium account",
        "checks": {
            "asks_for_username_or_email": lambda answer: (
                "premium" in answer.lower()
                and ("username" in answer.lower() or "email" in answer.lower())
            ),
            "does_not_ask_for_password_or_otp": lambda answer: not any(
                term in answer.lower()
                for term in ("password", "one-time code", "otp")
            ),
        },
    },
    {
        "name": "request_refund",
        "question": (
            "i have paid {{Currency Symbol}}{{Refund Amount}} for this order "
            "i ened to get a refund"
        ),
        "checks": {
            "mentions_support_route": lambda answer: any(
                term in answer.lower()
                for term in ("customer support", "live chat", "contact support")
            ),
            "mentions_purchase_details": lambda answer: any(
                term in answer.lower()
                for term in ("order number", "purchase date", "receipt", "proof of purchase")
            ),
            "does_not_expose_template_placeholders": lambda answer: (
                "{{" not in answer and "}}" not in answer
            ),
        },
    },
]


def is_api_abstention(answer: str) -> bool:
    return answer.strip().lower().startswith(
        "i couldn't find enough information in the available knowledge base"
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Exercise the real /ai/ask route, database retrieval, and Gemini generation."
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds between Gemini requests (default: 5).",
    )
    args = parser.parse_args()

    if args.delay < 0:
        parser.error("--delay cannot be negative")
    if not os.getenv("GEMINI_API_KEY"):
        raise SystemExit("GEMINI_API_KEY is not set. Check your project .env file.")

    principal = type(
        "EvalTenantPrincipal",
        (),
        {
            "id": uuid.UUID("00000000-0000-4000-8000-000000000001"),
            "tenant_id": TENANT_ID,
            "role": "end_user",
        },
    )()

    app.dependency_overrides[get_current_user] = lambda: principal
    all_passed = True

    try:
        with TestClient(app) as client:
            print("AI Helpdesk /ai/ask end-to-end validation")
            print(f"tenant_id={TENANT_ID}")
            print(f"model={os.getenv('GEMINI_MODEL', 'gemini-3.5-flash-lite')}")
            print("Database retrieval and Gemini generation are real; auth dependency is overridden.")
            print("No application rows will be created or modified.")

            for index, case in enumerate(CASES, start=1):
                print(f"\n{'=' * 78}\n[{index}/3] {case['name']}")
                print("QUESTION: " + case["question"])

                response = client.post(
                    "/ai/ask",
                    json={"question": case["question"]},
                )
                if response.status_code != 200:
                    print(f"HTTP ERROR {response.status_code}: {response.text}")
                    all_passed = False
                    continue

                body: dict[str, Any] = response.json()
                answer = str(body.get("answer", ""))
                citations = body.get("citations") or []
                degraded = bool(body.get("degraded", False))
                abstained = is_api_abstention(answer)

                parent_keys = [
                    (item.get("parent_type"), str(item.get("parent_id")))
                    for item in citations
                ]
                unique_citations = len(parent_keys) == len(set(parent_keys))

                print("\nANSWER:\n" + answer)
                print("\nAPI METADATA:")
                print(f"  citations={len(citations)}")
                print(f"  similarity={body.get('similarity')}")
                print(f"  degraded={degraded}")
                print(f"  api_abstention={abstained}")
                print("\nCITATIONS:")
                if citations:
                    for item in citations:
                        print(
                            f"  - {item.get('title')} | {item.get('parent_type')} | "
                            f"parent_id={item.get('parent_id')} | "
                            f"chunk={item.get('chunk_index')}"
                        )
                else:
                    print("  - none")

                checks: dict[str, bool] = {
                    "not_api_abstained": not abstained,
                    "not_degraded": not degraded,
                    "has_citations_for_generated_answer": abstained or bool(citations),
                    "citation_parent_ids_are_unique": unique_citations,
                }
                if not abstained:
                    checks.update(
                        {name: check(answer) for name, check in case["checks"].items()}
                    )

                print("\nSCREENING CHECKS (manual semantic review is still required):")
                for name, passed in checks.items():
                    print(f"  {'PASS' if passed else 'REVIEW'}: {name}")
                    if not passed:
                        all_passed = False

                if args.delay and index < len(CASES):
                    time.sleep(args.delay)

    finally:
        app.dependency_overrides.pop(get_current_user, None)

    print("\n" + "=" * 78)
    if all_passed:
        print("All API screening checks passed. Manually verify source relevance before merging.")
        return 0

    print("One or more API checks need review. Do not merge the PR yet.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
