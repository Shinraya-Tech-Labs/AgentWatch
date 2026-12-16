# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The PyPI publish workflow reads the section matching the release tag from this
file and uses it as the GitHub Release body, so keep each version's notes here.

## [Unreleased]

### Added
- `panoptis export <RUN>` writes a recorded run as a Markdown incident brief (default) or as JSONL evidence envelopes with `--format jsonl`. Output goes to stdout, or to a file with `--output`.
- `panoptis doctor` also checks the Python version, optional packages (`psycopg`, `pgvector`, `mcp`), storage directory permissions and free space, the database connection, and Redis when `REDIS_URL` is set. It exits 1 when a check reports FAIL.

## [0.4.3] - 2026-11-12

### Security
- **Claude Code hook: a call held for approval is decided by a person in PANOPTIS, not by Claude Code.** Up to 0.4.2 the hook answered an escalated call (for example `rm -rf ./dir`) with `permissionDecision: "ask"`. In Claude Code's auto mode that approved it without anyone seeing it, and the folder was deleted while the dashboard said "Held for approval". The hook now holds the call in the approval queue and waits. It answers `allow` only after someone approves it on the dashboard, and `deny` on reject, on timeout, or when no PANOPTIS dashboard is reachable. Verified with Claude Code 2.1.322 in auto mode on Windows.
- Hooks installed by 0.4.2 or earlier deny escalated calls at once (never `"ask"`) until `panoptis protect claude-hook install` is run again. `panoptis up` and `panoptis doctor` print `Claude Code hook in <path> is outdated, run panoptis protect claude-hook install again`.

### Added
- `panoptis protect claude-hook install --approvals dashboard|claude`: `dashboard` is the default, and `claude` is the explicit opt-in to Claude Code's own prompt. Also `--approval-timeout` (default 240 s, always at least 10 s shorter than the hook timeout, which now defaults to 300 s). The installed command carries `--hook-schema 2`.
- `install` turns on `"onFailure": "block"` when the installed Claude Code supports it (2.1.295 or later); `--no-on-failure-block` turns it off.
- `panoptis[router]` extra for `litellm`.
- The release gate checks that the dashboard shipped in the wheel was rebuilt from the tagged commit (`panoptis/_dashboard/build.json`).

### Changed
- The dashboard says "Held for approval" only for a call that is waiting in the approval queue. Rows record how each call ended: approved, rejected, timed out, withdrawn, no approver, or handed to the agent's own prompt.
- Approval cards lead with the command and a plain-English line such as "This deletes ./project and everything inside it". For high-risk calls the Approve button is outlined in red and reads "Approve anyway".
- The Decisions page no longer shows empty "Loop detection" / "Intent grounding" panels. When they have events they are titled "Repeated calls" and "Calls off the stated task", and the stage filter uses plain names.
- Timestamps are shown in the viewer's local time zone (UTC on hover).
- In local mode a rejected key (left over from an earlier `panoptis up` or another workspace) is refreshed from `/api/local/session` and the request retried once. If the key is still rejected, the dashboard says to restart `panoptis up`. Every page uses this, including the Advanced views.
- `rich` is no longer capped below 14 (`<16`). The cap downgraded rich 15 in shared environments and broke twine.
- `litellm` moved from the core dependencies to the `router` extra.
- README: install with pipx or into a virtualenv.

## [0.4.2] - 2026-11-11

### Fixed
- The first `panoptis up` on a brand-new store could answer the dashboard's first requests with errors ("table aw3_observations already exists", "database is locked"), reproduced on Windows with Python 3.14 and 3.12. The API's decisions, approvals and controls now share one store instead of opening three at once; the store switches the file to WAL once at initialisation instead of on every connection, sets an explicit 30 s busy timeout on every connection, serialises initialisation within a process and retries it when another process is initialising the same file.

### Added
- `scripts/repro_first_load.py` (a fresh store, `panoptis up`, the home screen's parallel requests) and a Windows CI job that runs it, the concurrent-initialisation tests and the `panoptis up` smoke test on Python 3.12 and 3.14.

## [0.4.1] - 2026-11-11

### Added
- Python 3.13 and 3.14 support: `requires-python` is `>=3.12` with no upper cap, and CI runs the tests and the clean-install `panoptis up` smoke test on 3.12, 3.13 and 3.14.
- First-run screen: a workspace nothing has reported to yet shows copy-paste setup for Claude Code, Cursor / MCP and a Python agent, with a live "waiting for your first agent session" status, instead of zero counts.
- `use_local_dashboard()` (`panoptis.protect`): makes the default pipeline record to the local store and send held calls to dashboard approvals. A bare `protect_tool` enforces but records nothing, so it never showed up on the dashboard.
- `panoptis demo` seeds sample data into a separate demo workspace (`<home>/demo`, its own store, keys and kill file) and serves it on port 8001; `panoptis demo --clear` deletes it; `--no-serve` seeds and exits.

### Changed
- `panoptis up` no longer seeds sample data: a fresh install starts empty. `--no-demo` is gone, and the local server no longer creates a demo tenant key.
- `panoptis demo live` and `demo offline` record in the demo workspace and link to its dashboard (port 8001), never to your own workspace.
- `panopti court verify` is now `panopti witness verify` (`court` still works), and `panopti.court` moved to `panopti.witness` (the old import path still works). `HypervisorProfile` is now `GuardProfile`, and the `panopti` demo's `ActiveSentinel` is `ActiveGuard`.
- The v1–v3 design documents moved from `docs/history/` to `docs/archive/history/` and are no longer published with the docs site.

### Removed
- The old browser playground (`panopti playground`, `panopti/playground.html`) and the landing site's `/playground` page.

## [0.4.0] - 2026-11-10

### Added
- **`panoptis up`**: the API and the dashboard on localhost with SQLite, no Docker, Postgres or Node. Creates local operator and demo keys in `<home>/local.json`, seeds a labelled demo tenant once, serves the dashboard on the same origin, signs it in automatically (loopback-only `/api/local/session`) and opens the browser. Protected agents on the machine use the same store by default.
- **`panoptis demo live`**: an OpenAI Agents SDK agent on a real model (`OPENAI_API_KEY` from the environment only) reads a poisoned issue; the injected upload is blocked and the force-push is held for approval, live on the dashboard. `--offline` / `panoptis demo offline` runs the same tools with a scripted agent.
- **OpenAI Agents SDK enforcement**: `protect_openai_agent()` / `protect_openai_agents_tool()` wrap `FunctionTool.on_invoke_tool`, so refused calls never run, decided arguments reach the tool, tool output is sanitized and held calls wait for a person. New extra: `panoptis[openai-agents]`.
- Dashboard home screen that answers "is my agent safe?": allowed / blocked / waiting counts, a plain-English decision feed (the decision API returns a truncated `action_preview`), approvals and an emergency stop. Frosted-glass theme; Policy, MCP and the Evidence Lab move under "Advanced"; mobile layout.
- The wheel ships the static dashboard (`npm run build:static`); CI smoke-tests a clean install of `panoptis up` (health, blocked and allowed calls, an approval, evidence verify).
- Landing page rebuilt (neo-brutalist) with a recorded demo, deployed to GitHub Pages.

### Changed
- The product name is PANOPTIS in CLI output, API docs, dashboard and docstrings. Environment variables (`AGENTWATCH_*`), the `~/.agentwatch` home and class names are unchanged.
- Gemini models in the cost tables: `gemini-3.5-flash-lite`, `gemini-3.8-flash`, `gemini-4-argon` at list prices (Gemini 1.5 is retired).
- `typer` is capped below 0.28 (its vendored click changes the parameter model).

### Removed
- `render.yaml`: it could not start a production API (no API key) and pinned a stale hostname.
- Root planning files moved to `docs/archive/`; `demo.py` and `real_agent.py` moved to `examples/`.

### Security
- Rate limits can no longer be bypassed with a made-up `Authorization` token or `X-Forwarded-For` header. The header counts only from proxies listed in the new `AGENTWATCH_TRUSTED_PROXIES`; **a deployment behind a proxy must set it**, or all its clients share one quota.
- Traffic without a credential can no longer exhaust the global limit for requests that present one.
- `/metrics` no longer carries client-supplied agent ids.
- `/metrics` labels requests by route template, so it no longer exposes session or tenant ids and cannot be grown with invented paths.
- A tenant can no longer revoke another tenant's API key by id.
- With tenant keys configured and no operator key, requests and WebSockets without a valid key are refused instead of getting default-tenant and operator access.
- With several tenants, a session that has left the in-memory collector is checked against the database instead of skipping the owner check.
- Cost budgets are kept per tenant, and erasure and operator pruning remove them. A budget used to survive erasure and reach whoever registered the session id next.
- Rollback checks that a checkpoint belongs to the caller's session and tenant before restoring anything. It used to accept any checkpoint id. The API creates no checkpoints today, so this could not be reached through it.
- Erasure removes the caller's checkpoint metadata and snapshots, and reports a failed target if any remain or if a checkpoint with no tenant was left in place.
- `tenant_id` holds 64 characters on new databases, the longest id tenant keys allow. **An existing PostgreSQL database needs the one-time migration in `docs/PERSISTENCE.md`** before it can store an id longer than 36 characters.
- A tenant-scope erasure that names another tenant now erases nothing. It used to erase the caller's own rows.
- Erasing an agent now reaches its events in sessions that belong to another agent. The signed receipt used to report success while those rows stayed.
- The RAG sanitizer works on the inspected output, so it can no longer bring back a redacted secret.

### Fixed
- The test suite no longer writes to `./data`. The audit log and v3 store stay in a temporary directory, and a run that changes either real file fails.
- Events published without awaiting are no longer lost at shutdown. They were dropped with no log and no count.
- An event refused for reusing another session's id reaches no subscriber, and a session claim that fails publishes nothing.
- A retried event no longer adds its tokens and cost to the session totals twice.
- Events with `status=failure` no longer answer 500 after being stored.
- `/health` and `/metrics` are exempt from the hourly limit, which failed container healthchecks after 100 checks. Both keep a per-minute limit, which `/metrics` did not have.
- Production no longer seeds demo data, which sent a false critical alert on every start.
- The HTTP event forwarder sends `AGENTWATCH_API_KEY`, and reports refused events at WARNING with a count.
- The API keeps its event loop on a 50 ms timer, so a reset self-pipe on Windows slows it down instead of hanging it. See `docs/PERSISTENCE.md`.

### Changed
- The test suite ends with every thread's stack if one test runs past `AGENTWATCH_TEST_TIMEOUT` (600 seconds), and fails a test when an earlier one leaked changed API rate limits.

## [0.3.1] - 2026-11-03

### Fixed
- Remediated ecosystem vulnerabilities AUDIT-09 through AUDIT-14:
  - Tenant API Key verification handles corrupted salt/hash payloads gracefully without 500 errors.
  - Multi-tenant observation retrieval (`Store.get_observation`) strictly scopes queries by `tenant_id` to eliminate IDOR vectors.
  - Thread-safe LRU eviction (50,000 key ceiling) and mutex synchronization on in-memory rate limiting and webhook idempotency trackers.
  - Mitigated reverse proxy path traversal and masked upstream internal network topology in dashboard API proxy.
  - Enforced security headers (`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`) across frontend responses.

### Added
- Ecosystem deep audit verification test suite (`tests/test_deep_audit_ecosystem.py`).
- Before vs Now comparative security audit specification and Tier 0.001% benchmarks.

## [0.3.0] - 2026-10-30

### Added
- Anti-tampering process and audit shield (`panopti.shield`, `panoptis.security.shield`): intercepts and blocks commands targeting guardians (`pkill`, `killall`) or destroying audit trails (`rm panopti.db`, truncate).
- Egress network and SSRF guard (`panopti.egress`, `panoptis.security.egress`): prevents SSRF and data exfiltration to private, loopback, and cloud metadata (`169.254.169.254`) ranges for HTTP tool calls.
- Emergency Kill Switch (`panopti.killswitch`, `panoptis.runtime.killswitch`): POSIX signal (`SIGUSR1`) & kill file (`.panopti.kill`) runtime fail-closed tripwire.
- Deterministic shadow replay (issue #751): `panoptis.replay.shadow` replays a recorded session against a model while every tool call is answered from the recorded evidence (nothing is executed), then classifies the result as `IDENTICAL_REPLAY`, `DETERMINISTIC_CORROBORATION`, `STOCHASTIC_MODEL_DIVERGENCE` or `INSUFFICIENT_EVIDENCE`. Includes `ToolEvidenceStore`, `ShadowReplayRunner`, `PromptCompletionModel` and a `StepFn` adapter. See `docs/v3/SHADOW_REPLAY.md`.
- Witness attestation (issue #738): `panoptis.evidence.merkle` (domain-separated Merkle tree with `0x00` leaf and `0x01` node prefixes, inclusion proofs, standalone `verify_inclusion`), `panoptis.evidence.attestation` (self-contained signed audit token with HMAC-SHA256, optional Ed25519, and field-level hash commitments) and `panoptis.evidence.shredding` (per-subject AES-256-GCM encryption with leaf hashes over the ciphertext). See `docs/v3/WITNESS_ATTESTATION.md`.
- `panoptis session export` now also writes `--format jsonl` (one event per line) and `--format csv` (fixed columns `event_type, timestamp, tool_name, confidence, status, session_id` plus a `metadata_json` column), backed by the stdlib-only `panoptis.telemetry.exporter` (`export_to_jsonl`, `export_to_csv`). Text that starts with `=`, `+`, `-` or `@` is prefixed with `'` in CSV so spreadsheets do not run it as a formula (issue #769).
- Enterprise Telemetry (OBS-008): OTLP export of agent reasoning traces mapping to OpenTelemetry span hierarchy, ensuring compatibility with Grafana, Jaeger, and Datadog via `BatchSpanProcessor`.
- Scheduled red-team automation (issue #399): externalized the attack corpus to `panoptis/security/payloads.json` (loadable via `load_corpus()`), plus a Celery task `panoptis.tasks.run_redteam` that runs the red-team harness on a schedule and returns a JSON vulnerability report (bypassed = guardrails that failed).
- PII/PHI redaction for telemetry (issue #398, CMP-003/004): `panoptis.security.redaction` masks SSNs, emails, medical diagnoses, and similar sensitive data as `[REDACTED]` (Presidio when installed via the `redaction` extra, else the GDPR/HIPAA regex detectors). Opt-in on the watcher (`GenericAdapter(redact=True)`) scrubs tool-call payloads before they are published/persisted, plus a `GET /api/v1/governance/eu-ai-act-report` Article 15 conformity export.
- Cost-aware model router (`panoptis.cost.complexity_router`): scores task complexity and routes to the cheapest model capable of handling it — simple subtasks to cheap models (e.g. Gemini Flash), advanced models reserved for complex work — with a budget ceiling and manual override, reusing the `DEFAULT_PRICING` table.
- Automated red-team safety harness (`panoptis.security.redteam` + `panoptis redteam` CLI): runs a curated corpus of simulated prompt-injection, path-traversal, credential-scan, and tool-misuse attacks through the detection layer (payloads scored, never executed) and emits a structured resilience report scoring how many attacks are defended vs. bypassed.
- CLI `--api-key` option (with `AGENTWATCH_API_KEY` env fallback) for the `status`, `sessions`, `export`, `compare`, and `session prune` commands, sending the `X-Api-Key` header to protected API endpoints, plus consistent 401 Unauthorized messaging.
- Temporal decay curve manager for episodic memory: importance-weighted exponential forgetting wired into `MemoryEngine` retrieval scoring, plus `prune_decayed()` background cleanup of stale low-importance entries (critical memories persist).
- Locust load-test suite (`tests/load/`) simulating weighted agent traffic.
- Auto-updating contributors wall (scheduled workflow + `contributors.json`).
- PyPI auto-publish workflow on `v*` tags and a PR test/coverage workflow.

### Changed
- Refactor (`#500`): Inlined `SilenceBaseline` attributes into `SilentFailureDetector`. Reduces file complexity and removes the redundant dataclass abstraction (also addresses `#478` and `#498`).

## [0.2.0-preview] - 2026-05-27

### Added
- Universal `watch()` one-line agent wrapper
- LangGraph, AutoGen, and Smolagents adapters
- OpenAI Agents adapter support
- Independent reasoning auditor (12 features)
- Safety engine with OWASP Agentic Top 10 checks
- Multi-agent causal DAG for failure tracing
- Causal memory graph (cross-session reasoning trails)
- 9 new frontend dashboard pages
- 205 test cases passing

### Fixed
- CORS wildcard + credentials bypass vulnerability (CORS fix)
- Hardcoded database password fallback to prevent unauthenticated database access (DB password hardening)
- `publish_sync` logging for silent exception drops
- Duplicate module tree import failures on startup

## [0.1.0] - 2026-05-22

### Added
- Initial release of AgentWatch core features
- Core architecture components: `watch()`, `SafetyEngine`, `EventBus`, FastAPI REST server, and Next.js dashboard UI
- `SafetyEngine` equipped with 40+ destructive command/query pattern detectors
- Independent reasoning auditor to verify reasoning steps pre-execution
- Live real-time WebSocket dashboard stream
- Git-backed session checkpointing and one-click rollback
- Claude Code, LangChain, and AutoGPT adapters
- 47 test cases passing
