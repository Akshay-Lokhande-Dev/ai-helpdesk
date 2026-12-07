# Scripts

Utility scripts for database maintenance, knowledge-base ingestion,
retrieval benchmarking, and RAG evaluation.

Run commands from the project root.

## 1. RAG Validation

| Script | Purpose | Database Impact |
|---|---|---|
| test_ai_api_e2e.py | Validates the real /ai/ask API, retrieval, and Gemini generation | Read-only |
| test_generation_fixes.py | Tests Gemini grounding, source selection, and citations | Read-only |
| eval_tenant_b_llm.py | Evaluates answerable and unanswerable queries | Read-only |
| stress_test_b.py | Checks Tenant B retrieval and cross-tenant isolation scenarios | Read-only |

Run:
- `python -m scripts.test_ai_api_e2e`
- `python -m scripts.test_generation_fixes`
- `python -m scripts.eval_tenant_b_llm`
- `python -m scripts.stress_test_b`

These scripts may make live Gemini API calls where applicable.

## 2. Retrieval Benchmarking

| Script | Purpose | Database Impact |
|---|---|---|
| benchmark_hnsw.py | Measures retrieval Hit@1, Recall@5, and latency | Read-only |

Run:
- `python -m scripts.benchmark_hnsw`

## 3. Knowledge Base Ingestion

| Script | Purpose | Database Impact |
|---|---|---|
| ingest_1k_support.py | Imports Bitext customer-support data | Writes KB articles and chunks |
| evals_support_faqs.py | Imports and evaluates customer-support FAQs | Writes KB articles and chunks |
| seed_fastapi_tenant_b.py | Imports FastAPI documentation into Tenant B | Writes KB articles and chunks |

Run:
- `python -m scripts.ingest_1k_support`
- `python -m scripts.evals_support_faqs`
- `python -m scripts.seed_fastapi_tenant_b`

These scripts require their respective datasets or source files.

## 4. Database Maintenance

| Script | Purpose | Database Impact |
|---|---|---|
| reindex_kb.py | Rebuilds KB chunks using current sanitization and chunking logic | Updates KB chunks |

Run:
- `python -m scripts.reindex_kb --tenant-id <TENANT_UUID>`

Use a dedicated evaluation tenant when testing. Avoid running maintenance
scripts against production data without a backup and review.

## Notes

- Configure database credentials and GEMINI_API_KEY in the environment.
- Run commands from the repository root.
- Review database impact before running ingestion or maintenance scripts.
- Live Gemini scripts may consume API quota.
