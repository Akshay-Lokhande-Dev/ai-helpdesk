"""End-to-end smoke test for the authenticated /ai/ask API.

Run the FastAPI app first, then from the repository root:
    python -m scripts.test_ai_api_live --tenant-slug eval-bitext-27

The script prompts securely for a tenant user's login credentials, logs in via
/auth/login, confirms the authenticated tenant via /auth/me, and submits three
read-only support questions to /ai/ask. It does not create or modify DB rows.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


EXPECTED_EVAL_TENANT_ID = "c17a20c3-830a-4ca4-be5a-50068721ec01"

CASES = [
    {
        "name": "create_premium_account",
        "question": "i dont know what i need to do to create a premium account",
        "checks": {
            "has_registration_details": lambda answer: all(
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


def request_json(
    base_url: str,
    path: str,
    payload: dict[str, Any] | None = None,
    token: str | None = None,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    try:
        with urlopen(request, timeout=120) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        details = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"{path} returned HTTP {exc.code}: {details}") from exc
    except URLError as exc:
        raise RuntimeError(
            f"Could not reach {url}. Is FastAPI running? Network detail: {exc.reason}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{path} returned a non-JSON response.") from exc


def is_api_abstention(answer: str) -> bool:
    return answer.strip().lower().startswith(
        "i couldn't find enough information in the available knowledge base"
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Call the live authenticated AI Helpdesk API for three read-only checks."
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("AI_HELPDESK_BASE_URL", "http://127.0.0.1:8000"),
        help="FastAPI base URL (default: http://127.0.0.1:8000).",
    )
    parser.add_argument(
        "--tenant-slug",
        default="eval-bitext-27",
        help="Tenant slug containing the evaluation KB.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=5.0,
        help="Seconds between /ai/ask requests (default: 5).",
    )
    args = parser.parse_args()

    if args.delay < 0:
        parser.error("--delay cannot be negative")

    print(f"API base URL: {args.base_url}")
    print(f"Expected evaluation tenant: {args.tenant_slug} ({EXPECTED_EVAL_TENANT_ID})")
    email = input("Tenant user email: ").strip()
    password = getpass.getpass("Tenant user password: ")

    if not email or not password:
        print("Email and password are required; no API requests were made.", file=sys.stderr)
        return 2

    try:
        login = request_json(
            args.base_url,
            "/auth/login",
            {
                "tenant_slug": args.tenant_slug,
                "email": email,
                "password": password,
            },
        )
        token = login.get("access_token")
        if not token:
            raise RuntimeError("/auth/login response did not contain access_token.")

        me = request_json(args.base_url, "/auth/me", token=token)
        actual_tenant_id = str(me.get("tenant_id", ""))
        if actual_tenant_id != EXPECTED_EVAL_TENANT_ID:
            raise RuntimeError(
                "Authenticated user is not in the expected evaluation tenant. "
                f"Expected {EXPECTED_EVAL_TENANT_ID}, got {actual_tenant_id or 'missing tenant_id'}. "
                "No /ai/ask questions were sent."
            )

        print(
            f"Authenticated: {me.get('email')} | role={me.get('role')} | "
            f"tenant_id={actual_tenant_id}"
        )

        all_passed = True
        for index, case in enumerate(CASES, start=1):
            print(f"\n{'=' * 78}\n[{index}/3] {case['name']}")
            print("QUESTION: " + case["question"])

            result = request_json(
                args.base_url,
                "/ai/ask",
                {"question": case["question"]},
                token=token,
            )

            answer = str(result.get("answer", ""))
            citations = result.get("citations") or []
            degraded = bool(result.get("degraded", False))
            similarity = result.get("similarity")
            abstained = is_api_abstention(answer)

            parent_keys = [
                (citation.get("parent_type"), str(citation.get("parent_id")))
                for citation in citations
            ]
            citations_unique = len(parent_keys) == len(set(parent_keys))

            print("\nANSWER:\n" + answer)
            print("\nAPI METADATA:")
            print(f"  citations={len(citations)}")
            print(f"  similarity={similarity}")
            print(f"  degraded={degraded}")
            print(f"  api_abstention={abstained}")
            print("\nCITATIONS:")
            if citations:
                for citation in citations:
                    print(
                        "  - "
                        f"{citation.get('title')} | "
                        f"{citation.get('parent_type')} | "
                        f"parent_id={citation.get('parent_id')} | "
                        f"chunk={citation.get('chunk_index')}"
                    )
            else:
                print("  - none")

            checks: dict[str, bool] = {
                "not_api_abstained": not abstained,
                "not_degraded": not degraded,
                "has_citations_for_generated_answer": abstained or bool(citations),
                "citation_parent_ids_are_unique": citations_unique,
            }
            if not abstained:
                checks.update(
                    {name: predicate(answer) for name, predicate in case["checks"].items()}
                )

            print("\nSCREENING CHECKS (review the answer and citations manually):")
            for name, passed in checks.items():
                print(f"  {'PASS' if passed else 'REVIEW'}: {name}")
                if not passed:
                    all_passed = False

            if args.delay and index < len(CASES):
                time.sleep(args.delay)

        print("\n" + "=" * 78)
        if all_passed:
            print("All API screening checks passed. Manually inspect source relevance before merging.")
            return 0

        print("One or more API screening checks need review. Do not merge the PR yet.")
        return 1

    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
