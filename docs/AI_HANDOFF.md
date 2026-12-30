# AI Data Pilot — Complete Context Handoff (for LLM analysis)

**Purpose of this document**: give an AI model (you) everything needed to
analyze what has been built, how it is implemented, and to propose
improvements. All numbers here are real measurements from artifacts in
`backend/bench_results/` (each with a manifest: git rev, model version,
dataset hash). Nothing is aspirational. When you propose changes, keep the
project's honesty rules (§7) — they are non-negotiable.

---

## 1. What this project is

Multi-agent analytics platform: natural-language questions → governed SQL
(Text-to-SQL agent **Atlas**), deterministic Python analytics, grounded RAG
answers (agent **Doc**). Built as an engineering case study for LLM/AI
Engineer roles: the differentiator is not the app itself but the
**measurement, evaluation and security discipline around it**.

- Stack: Python 3.13, FastAPI, SQLAlchemy 2, pydantic; React 19 + Vite;
  SQLite (app metadata + per-workspace analytics) / PostgreSQL / ClickHouse
  sources; LLM providers Z.ai (default) / OpenAI / Anthropic / Ollama;
  Langfuse observability (opt-in).
- Scale of the repo: ~7.6k lines of app code, ~5.6k tests in 26 files, ~3.6k
  eval/bench scripts, 27 docs, 10 ADRs, ~95 commits. **361 tests pass**, no
  API keys needed for the suite (~2.5 min idle; 6–15 min measured on a
  machine at load average ≈400).
- Solo-developed in stages 1–9 (below); each stage validated with tests and
  paired A/B runs where applicable.

## 2. How it is implemented (the load-bearing facts)

**Agents** (`backend/app/agents/`): `atlas.py` (983+ lines) — linear pipeline
for simple questions (planner LLM → SQL Guard → execute → deterministic
analytics → LLM prose answer); ReAct loop ≤6 steps for complex questions;
SQL self-correction ≤2 repair rounds (guard errors never retried). `doc.py`
— hybrid retrieval top-4 (BM25-IDF with Russian stemming + fastembed
vectors) → grounded answer with mandatory `[n]` citations and an abstention
contract ("if the context has no answer — say so, don't embellish").

**SQL Guard** (`backend/app/core/sql_guard.py`): SELECT/WITH-only,
single-statement, keyword blacklist (`load_extension`, `readfile`,
`sqlite_master` and 10+ more — added after bypass tests found real holes),
row cap 500 via wrapper, thread-pool timeouts 8 s local / 30 s remote.
Deterministic layer: numbers are ALWAYS computed in Python
(`core/analytics.py`), the LLM only writes prose — it never does arithmetic.

**Multi-tenancy** (fail-closed everywhere, `backend/app/tenancy.py`):
`TenantContext(workspace_id, user, origin)` from `X-Workspace-Id` header
(dev mechanism; production refuses a missing header with 403 — authn lands
in P1). Every tenant-scoped DB operation calls `require_workspace()` —
missing workspace ⇒ `TenantContextError`, never global access. Isolation
layers, each with regression tests:
1. Metadata: `workspace_id` on datasources/documents/scenarios/feedback;
   foreign id ⇒ 404 before any FS/DB access.
2. Uploads: `uploads/<ws>/<doc_id><ext>`; all paths built only from
   validated components (12-hex doc id, ws regex, ext whitelist) in
   `core/storage.py` — path traversal impossible by construction.
3. **Physical SQL isolation**: `data/csv_db/<ws>.db` per workspace —
   generated SQL naming a foreign table gets `no such table` (the
   permanent regression test was verified to FAIL on the pre-fix commit).
4. Exports: `exports/<ws>/`, name-as-id; `delete_workspace` CLI (dry-run
   default, files→metadata in one transaction, idempotent).
5. Credentials (P1.3, ADR-009): sealed with AES-256-GCM — KEK from env,
   DEK per workspace (HKDF), AAD `ws:field`, fresh nonce per seal.
   Fail-closed: no KEK ⇒ error; a blob never opens under another
   workspace/field; a meta without a workspace is refused (no default).
6. Audit trail (P1.4, ADR-010): `audit_log` in app.db is INSERT-only **by
   schema** (three SQLite triggers: UPDATE, DELETE, INSERT on an existing
   id), tenant-scoped, fail-closed on the workspace, fail-open on write
   (an audit outage never breaks the request — the opposite trade-off from
   #5, rationale in the ADR). Redaction by construction: secret-like keys
   and sealed blobs → `[REDACTED]`, strings >200 chars dropped. Write
   points: datasource create/delete, document upload/delete, chat
   completed/error, workspace deletion, credential seal/rotate/unseal
   failure — refused attempts recorded as `status='denied'`. One test
   boots the whole app (lifespan) with faked remote engines.

**Observability** (`backend/app/observability/adapter.py`): the only module
importing langfuse (v5, OTel-based); `SafeObservation` wrapper means
instrumentation can never break a request; redaction by default
(sha256+length; raw content only behind an explicit env flag); sampling via
contextvar drop-flag. Spans: root trace (status/duration/iterations),
planner/sql_execute(guard outcome)/answer, ReAct think/tool, doc.retrieval
(chunk ids+scores), doc.generation (citation validity), llm.complete
(all LLM calls), export.not_found (foreign-name attempts).

**Evaluation loop** (`backend/scripts/`, golden sets in
`backend/tests/golden/`):
- SQL v1: 50 cases (simple/join/join_complex/temporal/agg/edge/ambiguous/
  cross_source), execution-match Result Accuracy with Wilson 95% CI;
  v2: 20 harder cases. `eval_sql_full.py` records manifests, classifies
  infra failures separately (client timeouts / 429 never count as model
  failures), supports `--only` rerun.
- RAG: chunk-level 24-case set (confusable pairs, EN queries, negatives);
  Recall@k / Precision@k / MRR / nDCG per mode (bm25/vector/hybrid);
  `rag_judge.py` — LLM-judge of faithfulness/relevancy/citations/abstention
  with a 3-example calibration + known-good positive control.
- `compare_sql_evals.py --merge` — unified model table (merges reruns;
  infra failure never overwrites a real result); `check_regression.py` —
  CI gate that blocks only when baseline exceeds the candidate's Wilson CI
  upper bound (small-sample jitter never blocks); `error_analysis.py` —
  heuristic SQL failure taxonomy over artifacts.
- CI: fast pytest on push; deterministic eval suite weekly/manual;
  paid LLM runs never in CI.

## 3. Measured results (the honest table)

| Metric | Value | Conditions / limits |
|---|---|---|
| SQL Result Accuracy (v1, 50 cases) | GLM-4.5-flash **65.9%** (CI 51.1–78.1); GLM-4.6 40.0%; GLM-5.2 37.8% | execution match; ambiguous=exec-only; n=44–45 checked |
| After stage-4 prompt fix (paired A/B) | best model 64.4→**73.3%**, temporal 1/5→6/6 | paired same-session; +6/−2 flips |
| RAG retrieval (chunk-level, 24) | hybrid Recall@1 **1.0**, bm25-only 0.95, vector 1.0 | tiny corpus (10 built-in chunks) |
| RAG answer faithfulness (judge) | 0.75 → **1.0** after grounding/abstention prompt | judge calibration unstable (1/3–3/3); deltas directional, absolutes indicative |
| RAG abstention (negatives) | 3/4 → **4/4** | n=4 |
| E2E latency (full cycle, SSE) | 16.5–33.5 s p50 by model; first step 40–90 ms | LLM-bound; thinking phase adds +3…+26 s to first answer token (measured) |
| Load (external API) | free endpoint: 429 at concurrency 5; paid: 8/8 ok at c=10, p95=4×p50 | Z.ai, client-observed |
| Tenant isolation | 30+ cross-tenant tests across metadata, files, SQL and exports; the SQL regression fails pre-fix | verified via git worktree on the pre-fix commit |
| Credential sealing | 24 tests; 6 deliberately re-introduced defects each turn 1–8 named tests red | mutation check in a scratch copy; no KMS, never run on a real deployment |
| Audit trail | append-only by schema; all 11 write-point tests fail when the write points are absent | SQLite triggers; not tamper-evident against the DB-file owner |
| Tests | **361 passed** / 0 failed | no API keys; 6–15 min at load average ≈400 |

**Every external-API metric is client-observed** — it says nothing about
self-hosted inference. **GPU/self-hosted inference was never measured**
(blocked: no GPU/Docker/cloud creds; documented in
`docs/INFERENCE_BENCHMARK_GPU.md` with a ready unblock plan and EMPTY
results tables).

## 4. Stage history (what was done, in order)

1. Baseline benchmark: token-level TTFT/TPOT, load tests, SQL eval across
   5 GLM models; killed an unreproducible "~85%" README claim.
2. Methodology hardening: infra-failure classification, Wilson CIs, raw
   artifacts, context matrix (1k–32k), prefix probe.
3. Evaluation engineering: unified runner, chunk-level RAG set, LLM-judge,
   error taxonomy, regression gate, CI split; **security tests found real
   Guard holes** (`load_extension`/`readfile`/`sqlite_master` passed) —
   fixed test-first.
4. Quality engineering: paired A/B prompt fixes (Atlas + Doc); found and
   fixed a judge instrument bug (empty contexts — all stage-3 faith numbers
   were artifacts; documented in ADR-001 addendum).
5. Langfuse observability layer (opt-in, fail-safe, redaction-first).
6. Architecture assessment: LangGraph decision (deferred, ADR-002),
   SaaS plan, ADRs 002–006.
7. P0/P1 security: CORS hardening → tenant context & ownership →
   workspace-scoped uploads → per-tenant CSV sqlite (physical SQL
   isolation) → exports scoping + delete_workspace → hardening tests.
8. GPU benchmark — blocked externally, recorded honestly, zero invented
   numbers.
9. Portfolio packaging (EN): technical README with a "What's not verified"
   list, ARCHITECTURE, DEMO, TRADEOFFS, ADR EN-summaries.
10. P1.3 envelope encryption. A pre-commit re-read of the diff found three
    defects the first test pass (15 green) had missed — a TypeError that
    aborted app startup, unsealing defaulted to `ws_default` for every row,
    env-registered PostgreSQL without a workspace. Fixed, each with a test
    that fails on it (mutation check: 6 of 6 re-introduced defects caught).
11. P1.4 append-only audit log — schema-level invariant, a write point on
    every audited action, fail-open vs fail-closed trade-off documented.

Key ADRs (RU originals + EN summaries): 001 prompt-quality A/B + judge-bug
post-mortem; 002 LangGraph deferred with re-entry criteria; 003 multi-tenancy
→ PostgreSQL RLS end-state; 004 data isolation; 005 background jobs;
006 OIDC/RBAC; 007 per-tenant sqlite (why not a Guard allowlist);
008 exports scoping; 009 envelope encryption; 010 append-only audit log.

## 5. Known gaps — your improvement candidates (prioritized context)

**Product/security P1 tail** (planned, not built): app.db migration
SQLite→PostgreSQL + RLS (ADR-003); OIDC authn + RBAC (ADR-006 — the
workspace header is a dev mechanism only); rate limiting per workspace (a
single tenant can exhaust the provider's shared quota — 429 at c=5 measured
on the free endpoint).

**Built since the first handoff, with their own limits** (P1.3 envelope
encryption, P1.4 audit log): the KEK lives in env, not a KMS (P2), and
rotation is scripted but never rehearsed on a real deployment; the audit log
is readable via `GET /api/audit` (tenant-scoped) but does not cover reads,
scenario/feedback CRUD or aborted SSE
streams, has no retention policy and no tamper-evidence chain (the DB-file
owner can drop the triggers); audit rows carry no `user_id` until OIDC — and
before it lands, decide how to store one in an append-only table
(pseudonymised, rotatable without UPDATE): a requirement on ADR-006.

**Quality gaps (measured, from error taxonomy)**: aggregation (38% of
failures — rounding/column-set mismatches) and filter (28%) dominate;
`join_complex` 0–60% by model; temporal was fixed by year-grounding
(1/5→6/6) but sql_008 (avg duration, partner filter) still regresses;
`cross_source` broken by table-name hallucination in uploaded-CSV schemas
(model invents table names instead of using src_csv_*).

**Agent behavior**: ReAct loop (≤6 steps) doesn't reach `finish` on the
free model — it now explores meaningfully (post rows-preview fix) but
exhausts the budget; step-limit vs thoroughness is an open trade-off.
Self-correction is UNMEASURABLE on the golden set (SQL always executed
first try across 250+ requests — 0 repair rounds) — needs deliberate
failure-injection cases.

**Streaming**: SSE streams agent steps, not tokens; `provider.stream_events()`
exists (reasoning/answer split, no-leak) but no route consumes it — token
streaming to the UI is unbuilt.

**Judge**: calibration unstable between runs; single judge, same provider
family as answers (self-judging bias); a cross-provider or stronger judge
is a prerequisite for trusting absolute faithfulness.

**Cost accounting**: empty by policy — no verified per-token tariffs, so
reports carry token counts and leave $ fields blank rather than inventing.

**Misc**: README.ru not synchronized with the EN technical README
(intentional, noted in EN header); frontend untouched since stage 0;
legacy flat export files remain readable by ws_default forever (by
design); LangGraph re-entry triggers documented in ADR-002.

## 6. Non-negotiable rules (violating these invalidates a proposal)

1. Never fabricate metrics; every claim must trace to an artifact with a
   manifest or to a new measurement you specify how to run.
2. SQL Guard must not be weakened to improve accuracy (it's a security
   boundary, not a prompt-tuning knob).
3. Execution Accuracy ≠ Result Accuracy (running ≠ correct) — never merge.
4. External-API latency is NOT self-inference performance — keep the
   levels separate.
5. Fail-closed tenancy: no code path may widen a missing workspace into
   global access.
6. Observability must never break the request path (SafeObservation
   contract); redaction stays the default.
7. Small-sample honesty: overlap of Wilson CIs ⇒ "not significant", not
   "winner"; don't block releases on single-metric noise.

## 7. Conventions (follow in any proposed change)

Commits: first line ≤72 visible chars (em dash = 1), body explains
what+why with ADR/report links; explicit `git add <path>` (never `-A`);
bench artifacts ride the commit of the stage they belong to by meaning, or
get a `bench: <what>` commit; no commit/push without the owner's explicit
approval. Tests: deterministic, no API keys in CI; paid LLM runs are
manual. Historical artifacts are never rewritten. Regression tests are
proved, not assumed: re-introduce the defect (mutation check in a scratch
copy) or run on the pre-fix commit via git worktree, and record which tests
go red. Tenant-binding code must be tested with at least one non-default
workspace and through the real startup path — a suite that only ever uses
`ws_default` passed 332 green with a defect that aborted app startup.

## 8. Suggested analysis prompts (use one)

- "Audit the multi-tenancy implementation for remaining cross-tenant
  leakage paths; rank by exploitability; propose minimal fixes in the
  project's style (test-first, fail-closed)."
- "The SQL agent's top failure classes are aggregation (38%) and filter
  (28%) mismatches. Propose prompt/tooling changes likely to move Result
  Accuracy without regressing simple queries; design the paired A/B."
- "Design the SQLite→PostgreSQL+RLS migration (ADR-003) as an incremental
  plan where every step keeps the 361-test suite green; include replacing
  the audit log's SQLite triggers with REVOKE + a write-only role."
- "The audit log (ADR-010) has no retention and no
  tamper-evidence chain. Propose the smallest design for each
  (retention as an explicit logged operator action;
  hash chain) with tests, in the project's style. The read API
  (`GET /api/audit`) is done."
- "Evaluate whether token-level SSE streaming can be added without
  breaking the existing step-event contract; sketch the route + tests."

## 9. Verification commands (ground truth)

```bash
cd backend && pytest -q                          # 361 passed
python scripts/encrypt_credentials.py            # credential migration: DRY RUN by default
python scripts/eval_rag.py                       # deterministic retrieval metrics
python scripts/compare_sql_evals.py --merge      # model table from artifacts
python scripts/error_analysis.py                 # failure taxonomy
```
Full code bundle for deep analysis: run
`python scripts/build_context.py` (repo root) → `context_full.md`
(~everything: docs + key sources + tests listing, with token estimate).
