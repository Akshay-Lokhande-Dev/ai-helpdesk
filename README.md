# AI Helpdesk

A multi-tenant IT service management (ITSM) backend built with Python, FastAPI, and PostgreSQL. It provides tenant-scoped ticket workflows and an AI knowledge assistant that retrieves relevant knowledge-base (KB) content before generating an answer.

**Project status: in progress.** Ticket management, authentication, role-based access, comments, activity timelines, KB ingestion services, hybrid retrieval, and the authenticated AI question endpoint are implemented. ServiceNow migration, a public KB management API, a frontend, and production deployment are not implemented.

## What works today

- **Multi-tenant data model:** tenants, users, tickets, ticket comments, ticket events, KB articles, and content chunks in PostgreSQL using SQLAlchemy.
- **Authentication and authorization:** JWT access tokens, Argon2 password hashing, and admin, agent, and end-user roles.
- **Ticket workflows:** create, list, and retrieve visible tickets; agents and admins can update ticket state, priority, assignee, and resolution.
- **Comments and timeline:** public/internal comments and a timeline combining comments with ticket events. End users receive filtered views.
- **Tenant-scoped access:** ticket queries and AI retrieval are scoped to the authenticated user's tenant. End users see their own tickets; agents and admins have broader access within their tenant.
- **KB ingestion service:** chunking, content hashing, embedding generation, and synchronization of stored chunks when articles change or are re-ingested.
- **AI question endpoint:** authenticated `POST /ai/ask` retrieves tenant-scoped KB context, generates a grounded answer using Gemini, and returns citation metadata.
- **Hybrid retrieval:** pgvector semantic search and PostgreSQL full-text search (FTS) combined using Reciprocal Rank Fusion (RRF).
- **Evaluation and tests:** golden-set evaluation, Tenant B retrieval stress-test scripts, cross-tenant isolation checks, and AI API tests.

## AI and RAG architecture

### Request flow

1. An authenticated user sends a question to `POST /ai/ask`.
2. The question is embedded using `all-MiniLM-L6-v2`.
3. Retrieval is restricted in SQL to the authenticated user's tenant and the knowledge visibility allowed for their role.
4. pgvector vector search and PostgreSQL full-text search (FTS) independently produce candidate pools.
5. The candidate IDs are unioned, so a result found by FTS can enter the candidate set even when it is outside the vector top-pool.
6. Reciprocal Rank Fusion (RRF) combines the vector and keyword ranks.
7. A hybrid distance gate filters weak matches. A keyword candidate is admitted only when its vector distance is within `max_distance + 0.15`; vector candidates must be within `max_distance`.
8. Retrieval returns up to five chunks, with a maximum of two chunks per parent article.
9. Retrieved sources are sent to Gemini as source-labelled JSON. The model is instructed to answer only from those sources and cite them with labels such as `[S1]`.
10. The API returns the answer, only the source citations referenced by the answer, a nearest-source cosine similarity value where available, and a `degraded` flag.

### Retrieval guardrails

- **SQL-level tenant isolation:** vector search, FTS, and candidate materialization each apply the authenticated user's tenant filter. A user from another tenant cannot retrieve another tenant's KB content, including when the user has an admin role.
- **Role-aware KB visibility:** end users retrieve published KB articles whose chunk visibility is public; agents and admins can also retrieve internal KB content.
- **Support-query normalization:** a narrowly detected trailing attempt to override prior instructions is removed before retrieval and generation. The same normalized support question is used for embeddings, FTS, and Gemini so unrelated suffix text does not change retrieval. This heuristic is not a complete prompt-injection detector or a substitute for model and backend safeguards.
- **Product and service scope:** Gemini is instructed not to transfer procedures between different products or services. A generic account-password article is not sufficient evidence for an Outlook or Microsoft 365 password-reset procedure unless the source explicitly establishes that applicability.
- **Independent candidate pools:** vector and FTS results are unioned before scoring, rather than requiring every FTS result to already be present in the vector top-pool.
- **Hybrid distance gate:** vector candidates must be within `max_distance`; FTS candidates can be rescued only when their vector distance is no greater than `max_distance + 0.15`.
- **Parent-level diversity:** no more than two chunks from the same parent article are returned.
- **Grounded citations:** Gemini is instructed to cite source labels. Answers without a valid source label, or with an unknown source label, are treated as abstentions. The API returns only the cited source rows.
- **Abstention:** if retrieval returns no relevant context, the API returns a standardized knowledge-base limitation message without invoking the LLM. Gemini is also instructed to abstain when the sources do not contain the answer; the API maps that outcome to the same user-facing message.

Cross-tenant requests are blocked by tenant-scoped SQL retrieval; the LLM is not used to enforce tenant boundaries. The cosine similarity value is a vector-distance-derived score, not a calibrated probability that the answer is correct.

### Degraded fallback

If `GEMINI_API_KEY` is missing or Gemini generation fails, the generation service returns the first non-empty retrieved chunk as a fallback and marks the response `degraded: true`. The API cites that fallback chunk. This fallback is not equivalent to a generated, context-synthesized answer.

### Langfuse RAG tracing

The Langfuse trace records the request, retrieval lineage, prompt construction, Gemini generation, and final API citations:

- The root `ai-helpdesk-rag-pipeline` observation stores the PII-masked question and final citation response.
- `vector-db-retrieval` stores the retrieved KB article/chunk IDs, titles, chunk indexes, vector distances, and RRF scores.
- `llm-generation` stores retrieved source references, the prompt source (`app/services/generate.py:SYSTEM_INSTRUCTION`), and prompt version.
- `gemini-generate-content` stores the system instruction, source labels, model parameters, masked answer, citation labels, and the KB references mapped to those labels.

By default, source chunk text is omitted from Langfuse. To inspect the full prompt context, set `LANGFUSE_CAPTURE_PROMPT_CONTENT=true` in the API service's environment and redeploy. This sends the stored `content_masked` chunks to Langfuse. The ingestion mask currently targets email addresses and phone numbers; it does not guarantee removal of names, account identifiers, or every other confidential detail. Enable this option only when the KB content is approved for Langfuse storage.

`RAG_PROMPT_VERSION` defaults to `inline-v1`. Increment it when you intentionally revise the inline system prompt so traces can be compared by prompt revision.

### Production observability and user feedback

The AI request is instrumented as a Langfuse trace with nested retrieval and Gemini generation observations:

- Root trace: PII-masked question, final answer, response citations, request status, and total/retrieval/generation latency.
- Retrieval span: masked query, candidate/result counts, retrieved article and chunk references, vector distance, RRF score, embedding model, and retrieval latency.
- Gemini generation: prompt source/version, cited source references, citation validation, provider response ID/finish reason, input/output/thinking token counts, and generation latency. Token usage is sent to Langfuse as generation usage details; cost is inferred only when a matching model price is configured in Langfuse Project Settings.
- Outcomes and errors: requests are classified as completed, abstained, degraded, or failed. Citation validity and abstention are stored separately from backend failures. Uncaught request/retrieval failures are marked as failed observations. Gemini failures are captured on the generation observation and the parent trace records the degraded fallback reason.
- User feedback: the AI answer card has Helpful / Not helpful controls. `POST /ai/feedback` stores feedback in PostgreSQL and sends a Boolean `user-feedback` score to the associated Langfuse trace when a trace ID is available.

The API stores a minimal `ai_request_logs` row for each request so feedback can only be attached to an AI answer generated by the same authenticated user in the same tenant. It stores request/trace IDs, status, model, latency, token counts, and error type; it does not persist the raw question or answer. Feedback comments are optional and should not contain passwords, one-time codes, payment data, or other secrets.

The Docker image runs `alembic upgrade head` before starting Uvicorn, so the additive AI telemetry and feedback tables are migrated on deployment. For multi-replica deployments, prefer a single release/migration job instead of running migrations concurrently from every replica.

### Citation response

The AI response includes citation metadata for the source rows referenced by the generated answer: `parent_type`, `parent_id`, `title`, and `chunk_index`. It also includes the nearest cited source's cosine similarity value where available and the `degraded` status.

## Evaluation-driven engineering

Evaluation exposed retrieval and answer-generation edge cases. The following changes were made in response to those failures:

### 1. Keep useful chunks from the same article

Retrieval originally risked dropping later troubleshooting or footer content when deduplicating by article. The per-parent limit was changed to allow up to **two chunks per article**, preserving relevant sections such as `chunk_index=1` without allowing one article to dominate the context.

### 2. Gate keyword matches using vector distance

FTS can find exact technical terms even when semantic similarity is weaker, but keyword matches alone can introduce unrelated content. The hybrid query therefore allows a keyword match only when its vector distance is within `max_distance + 0.15`. This helped retain exact-term matches such as Okta metadata XML while filtering unrelated queries.

### 3. Distinguish unsupported features from missing information

The Gemini system prompt was revised to answer clearly when retrieved documentation explicitly says a feature is unsupported or a user is ineligible. Examples include SMS 2FA and auto-renewal refunds. This avoids treating an explicit negative answer as a reason to abstain.

### 4. Mask personal contact details before embedding

KB article titles and bodies are passed through `mask_pii()` before chunking, hashing, embedding, and writing to `content_chunks`. Email addresses and phone numbers are masked by default. An ingestion caller can explicitly allowlist public business contact email addresses with the `allowed_emails` argument; this keeps the decision explicit instead of preserving every email address in tenant content. The original `kb_articles` source body is not modified. Incoming questions are also masked before being sent to Gemini. Existing stored chunks must be rebuilt once with `python -m scripts.reindex_kb`; the script supports `--tenant-id` and repeated `--allow-email` arguments.

## Evaluation and benchmarks

The figures below are historical local baseline results from the previous implementation. The retrieval and generation changes on this branch have not yet been benchmarked against the same seeded database and datasets. Re-run the evaluations before presenting these numbers as results for this branch. Retrieval latency also depends on the machine, database state, and embedding-model warm-up; it is not a production SLA.

## Vector Indexing & Scale Benchmark (pgvector HNSW)

To validate retrieval performance at scale, 1,000 deduplicated customer support articles (`bitext/Bitext-customer-support-llm-chatbot-training-dataset`) were ingested into Tenant B, bringing the `content_chunks` table to **2,176 chunks** (2,144 in Tenant B).

An HNSW index (`vector_cosine_ops`, `m=16`, `ef_construction=64`) was added via Alembic migration and verified using PostgreSQL `EXPLAIN ANALYZE` and a deterministic 100-query benchmark:

| Metric (2,176 Chunks) | Without Index (`Seq Scan`) | With HNSW Index (`Index Scan`) | Result |
| :--- | :--- | :--- | :--- |
| **Query Plan** | `Seq Scan` + `top-N heapsort` | `Index Scan using ix_content_chunks_embedding_hnsw` | Approximate nearest-neighbor index lookup |
| **Pure SQL Execution Time** | ~9.04 ms | **1.45 ms** | **~6.2x faster** |
| **Recall@5 (100-query eval)** | 43.0% | **43.0%** | **0% recall loss** |
| **Hit@1 (100-query eval)** | 27.0% | **27.0%** | Consistent |

### Key Engineering Findings
* **Database vs. CPU Bottleneck:** End-to-end Python retrieval latency (~25–42 ms) is dominated (~95%) by local CPU query embedding (`all-MiniLM-L6-v2`), while PostgreSQL vector search takes ~1.45 ms.
* **Multi-Tenant Post-Filtering:** `EXPLAIN ANALYZE` confirmed that `pgvector` traverses the HNSW graph first and post-filters on `tenant_id` (`Rows Removed by Filter: 6`), highlighting when `hnsw.iterative_scan` becomes necessary for smaller tenants at larger scale.

### Tenant A — Golden Set

**Dataset:** 21 KB articles and 55 questions: 42 answerable and 13 unanswerable.

| Metric | Result |
|---|---:|
| Retrieval Hit@1 (answerable) | 41/42 (98%) |
| Retrieval Recall@5 (answerable) | 42/42 (100%) |
| Unanswerable / abstention accuracy | 100% |

These are retrieval and abstention measurements, not a factual correctness score for generated answers. The current full evaluation also requires valid source citations, but it still does not independently judge whether every generated claim is factually correct.

The checked-in `golden_set.json` contains 55 queries. Run the evaluation against a database seeded with the matching Tenant A KB content:

```bash
python eval_golden.py
python eval_golden.py --retrieval-only
```

### Tenant B — FastAPI documentation stress test

**Dataset:** 50 real-world FastAPI Markdown documents, ingested as 472 chunks in Tenant B.

| Measurement | Reported result |
|---|---:|
| Average retrieval latency (CPU) | ~35.2 ms |
| Maximum retrieval latency (CPU) | 143.7 ms |
| Degradation to Tenant A golden-set results | 0% |
| End-to-end Tenant B LLM evaluation | 5/5 passed |

The stress test checks in-domain FastAPI questions and cross-tenant retrieval attempts. The separate LLM evaluation is implemented in `scripts/eval_tenant_b_llm.py`.

```bash
python -m scripts.seed_fastapi_tenant_b
python -m scripts.stress_test_b
python -m scripts.eval_tenant_b_llm
```

The FastAPI seeding script expects Markdown documentation under `/tmp/fastapi-docs/docs/en/docs`.

### Tenant B — Customer support FAQ retrieval benchmark

**Dataset:** `MakTek/Customer_support_faqs_dataset`, with 200 FAQ articles and approximately 672 total chunks in Tenant B.

| Metric | Reported result |
|---|---:|
| Retrieval Hit@1 | 194/200 (97.0%) |
| Retrieval Recall@5 | 200/200 (100.0%) |
| Average retrieval latency (CPU) | ~225.0 ms |

This is a retrieval benchmark: each FAQ question is used to check whether its corresponding article is retrieved. It does not measure generated-answer correctness.

```bash
python -m scripts.evals_support_faqs
```

### Cross-tenant isolation checks

Reported checks found no cross-tenant data leakage across:

- SQL retrieval constrained by tenant ID.
- `parent_id` disjointness assertions between tenant datasets, including queries performed as a Tenant B admin.
- End-to-end Tenant B LLM evaluation, where cross-tenant content is not available as retrieved context.

These checks provide evidence for the tested datasets and queries; they are not a formal security audit.

## Tests

Run the test suite:

```bash
pytest -v
```

The checked-in tests cover:

- `tests/test_isolation.py`: tenant-scoped retrieval, cross-tenant isolation for Tenant B admins, tenant separation for FastAPI documentation, and out-of-domain threshold blocking.
- `tests/test_ai_api.py`: authentication enforcement, mocked AI responses, retrieval-level abstention, LLM-level abstention, HTTP-level tenant isolation, and citation filtering.
- `tests/test_rag_services.py`: PII masking, sanitization before embedding/storage, FTS/vector candidate-union regression coverage, blank-query handling, source-labelled prompts, citation validation, chunk boundaries, and degraded fallback behaviour.
- `tests/test_gemini_integration.py`: an opt-in live Gemini API test. It is skipped unless `RUN_GEMINI_INTEGRATION=1` and `GEMINI_API_KEY` are set.

The earlier duplicate Tenant B isolation test has been renamed so it no longer shadows the first test definition. The API and database-isolation tests still require a configured PostgreSQL database with the expected tenant and KB seed data. The service tests use fakes for the database and Gemini client. The live Gemini test makes an external API call and may consume API quota. The repository does not currently have a self-provisioning CI test workflow.

## API endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/health` | Application health check |
| GET | `/db-check` | Database connectivity check |
| POST | `/auth/login` | Authenticate using tenant slug, email, and password |
| GET | `/auth/me` | Get the current authenticated user |
| POST | `/users` | Create a user (admin only) |
| GET | `/users/test/{user_id}` | Admin-only diagnostic user lookup, restricted to the admin's tenant |
| GET | `/tickets` | List up to 50 tickets visible to the current user |
| POST | `/tickets` | Create a ticket for the current user |
| GET | `/tickets/{ticket_number}` | Retrieve a visible ticket by ticket number |
| PATCH | `/tickets/{ticket_id}` | Update ticket fields (agent/admin only) |
| POST | `/tickets/{ticket_id}/comments` | Add a comment |
| GET | `/tickets/{ticket_id}/comments` | List comments visible to the current user |
| GET | `/tickets/{ticket_id}/timeline` | Retrieve the ticket activity timeline |
| POST | `/ai/ask` | Retrieve KB context and generate an AI-assisted answer with trace and usage metadata |
| POST | `/ai/feedback` | Save authenticated Helpful / Not helpful feedback and link it to the AI request trace |

Interactive API documentation is available at `http://127.0.0.1:8000/docs` when the application is running.

## Technology

| Area | Technology |
|---|---|
| Language | Python 3.12 |
| API framework | FastAPI |
| Validation | Pydantic |
| Database | PostgreSQL 16 |
| ORM and migrations | SQLAlchemy, Alembic |
| Vector search | pgvector |
| Full-text search | PostgreSQL TSVECTOR / FTS |
| Embeddings | Sentence Transformers, `all-MiniLM-L6-v2` (384 dimensions) |
| LLM | Google Gemini |
| Authentication | JWT |
| Password hashing | Argon2 |
| Local database environment | Docker Compose |
| Tests | Pytest, FastAPI TestClient |

## Run locally

### Requirements

- Python 3.12
- Docker and Docker Compose
- A Gemini API key for normal LLM answer generation

### Setup

```bash
git clone https://github.com/Akshay-Lokhande-Dev/ai-helpdesk.git
cd ai-helpdesk

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Optional dependency for the Hugging Face FAQ dataset evaluation script
pip install -r requirements-eval.txt

cp .env.example .env
# Edit .env and add the values listed below.

docker compose up -d
alembic upgrade head
uvicorn app.main:app --reload
```

### Environment variables

Set the database credentials and connection string in `.env`. The Compose file exposes PostgreSQL on host port `5433`:

```env
POSTGRES_USER=your_database_user
POSTGRES_PASSWORD=your_database_password
POSTGRES_DB=ai_helpdesk
DATABASE_URL=postgresql+psycopg://your_database_user:your_database_password@localhost:5433/ai_helpdesk
SECRET_KEY=your_long_random_secret
GEMINI_API_KEY=your_gemini_api_key
GEMINI_MODEL=gemini-3.5-flash-lite
```

`SECRET_KEY` is required for JWT signing. `GEMINI_API_KEY` enables Gemini generation; without it, the service uses the degraded top-chunk fallback described above. `GEMINI_MODEL` selects the model and defaults to `gemini-3.5-flash-lite`. Do not commit `.env` or real credentials.

### Useful commands

```bash
# Start the database
docker compose up -d

# Apply database migrations
alembic upgrade head

# Run the API
uvicorn app.main:app --reload

# Run tests
pytest -v

# Opt in to a real Gemini API request (uses your GEMINI_API_KEY)
RUN_GEMINI_INTEGRATION=1 pytest -v tests/test_gemini_integration.py

# Rebuild all existing KB chunks with current sanitization and chunking
python -m scripts.reindex_kb
# Optionally scope to one tenant and preserve a trusted public contact email:
# python -m scripts.reindex_kb --tenant-id YOUR_VALID_TENANT_UUID --allow-email support@example.com

# Run the golden-set evaluation
python eval_golden.py
```

## Project structure

```text
ai-helpdesk/
├── app/
│   ├── routers/
│   │   ├── ai.py
│   │   ├── auth.py
│   │   ├── comments.py
│   │   ├── tickets.py
│   │   ├── timeline.py
│   │   └── users.py
│   ├── services/
│   │   ├── chunking.py
│   │   ├── embeddings.py
│   │   ├── generate.py
│   │   ├── ingest.py
│   │   └── retrieval.py
│   ├── auth.py
│   ├── db.py
│   ├── deps.py
│   ├── models.py
│   ├── queries.py
│   ├── schemas.py
│   └── main.py
├── alembic/
│   └── versions/
├── scripts/
│   ├── eval_tenant_b_llm.py
│   ├── evals_support_faqs.py
│   ├── reindex_kb.py
│   ├── seed_fastapi_tenant_b.py
│   ├── smoke_test.py
│   └── stress_test_b.py
├── tests/
│   ├── test_ai_api.py
│   ├── test_gemini_integration.py
│   ├── test_isolation.py
│   └── test_rag_services.py
├── eval_golden.py
├── golden_set.json
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── requirements-eval.txt
├── .env.example
├── alembic.ini
├── pytest.ini
└── ERRORS.md
```

## Current limitations

- No ServiceNow migration or import/reconciliation workflow yet.
- No public KB CRUD or document-upload API; KB ingestion is currently implemented as an internal service and scripts.
- No admin-facing analytics dashboard yet; request-level telemetry is stored in PostgreSQL and detailed traces/feedback scores are available in Langfuse.
- `GET /users/test/{user_id}` is now admin-protected and tenant-scoped, but it remains a diagnostic endpoint that should be removed before production deployment.
- The AI endpoint uses KB retrieval only; it cannot fetch live order, shipment, billing, or other external transactional status without a corresponding integration. It can explain documented procedures but must not claim to have checked a live record.
- Ticket numbers are generated as random `T-XXXXXXXX` identifiers.

## Author

**Akshay Lokhande**

- GitHub: [Akshay-Lokhande-Dev](https://github.com/Akshay-Lokhande-Dev)
- Repository: [ai-helpdesk](https://github.com/Akshay-Lokhande-Dev/ai-helpdesk)

---

Built as a practical project to explore backend engineering, tenant-aware ITSM workflows, hybrid retrieval, and evaluation-driven RAG development.