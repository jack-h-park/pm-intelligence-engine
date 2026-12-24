# PM Intelligence Engine

A provider-neutral Python service that turns incoming signals into a
traceable, human-gated decision workflow. It is designed to work with
operator-supplied context and integrations; no private context or credentials
are included in this repository.

## Workflow

`SENSE → DECIDE → LEARN`

- **SENSE** normalizes an incoming signal. In `insights` mode, it records
  outside material as Insights instead, and a run starts when a person
  confirms a product and a question.
- **DECIDE** runs seven typed stages, including four independent evaluations
  and explicit human approval gates.
- **LEARN** persists the run and exports structured artifacts for downstream
  systems.

The engine supports Claude and OpenAI through the `LLMProvider` protocol,
SQLite persistence, a FastAPI API, and a regression/evaluation harness. With
`LLM_PROVIDER=openai`, retryable GPT-6 Sol failures fall back to Claude Sonnet 5;
retryable GPT-6 Luna failures fall back to Claude Haiku 4.5. Other model IDs and
non-retryable errors do not switch providers. Stage metadata records the model
that actually returned the answer.

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,openai]"
cp .env.example .env
# Set OPENAI_API_KEY and ANTHROPIC_API_KEY for the OpenAI fallback chain.
uvicorn app.api.main:app --reload
```

The `openai` extra installs both provider SDKs because the OpenAI provider uses
the Anthropic SDK for its same-tier retryable-failure fallback. On a deployed
service, install `.[openai]` into the same Python environment selected by its
service definition before restarting it with `make service-restart`.

On a Mac with the system LaunchDaemon configured, use
`make service-status` to inspect the system registration. Install, uninstall,
start, stop and restart from the administrator's system maintenance procedure.
To restart the installed service, run
`sudo /bin/launchctl kickstart -k system/com.jackpark.pm-engine` and check
`make service-status` and `/health`. The GUI service commands stop if a system
registration or plist exists. For a render-only check, set `PLIST_DST` to a
separate file.

All authenticated endpoints require `PM_PLATFORM_API_TOKEN`; `/health` is the
only unauthenticated endpoint. The default context and wiki roots are local
directories. Provide your own context files or override the paths in `.env`.

## Development

```bash
pytest -q
ruff check app tests eval
mypy --strict app
python eval/runner.py
```

The evaluation fixtures are examples only. Replace them with domain-appropriate
fixtures before using the engine for production decisions. Do not commit API
keys, generated databases, run archives, or private context repositories.

## Tracing

Off unless `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are set (see `.env.example`); with
them, `app/telemetry.py` exports plain OpenTelemetry spans to Langfuse. Install the extra
with `pip install -e '.[telemetry]'`. Telemetry never breaks a run: setup fails open, and
every span helper is a no-op when tracing is off.

**What is traced.**

| Span | Where | Children |
|---|---|---|
| `stage s1` … `stage s7` | each pipeline stage, including S1/S2 run by `_execute_s1_s2` | the stage's `llm call`s |
| `insight job` | one claimed Insight job that reaches a model call | `insight analysis`, `insight knowledge verdict`, `insight product relevance` |
| `insight triage`, `insight retrieval expansion` | the pre-Candidate calls | their `llm call` |
| `llm call` | every provider call, from `TracingLLMProvider` — the configured provider and the S2K bridge alike | — |

**Sessions.** Spans carry `langfuse.session.id`, so related work groups in one session:

- an Insight's worker spans use `insight:<candidate_id>` (`telemetry.insight_session`);
- a decision request stores that same key as the run's `origin_trace_id`, so the run's stages
  join the analysis it was made from;
- a run started through `POST /runs/start` uses the caller's `origin_trace_id`, if one was sent.

`GET /insights/{id}/evidence` returns `candidate_id`, so a reader can link an Insight to its
session without storing anything.

**Two things that are easy to break.**

- *The export filter.* The Langfuse SDK's default filter exports only its own spans, spans
  with `gen_ai.*` attributes, and known LLM instrumentation scopes. Every stage and job span
  here is none of those. `setup_tracing()` therefore passes `should_export_span`, which
  exports this service's own scope and defers to the default for everything else. Without
  it, only the `llm call` spans arrive, parentless and with no session. In-memory exporter
  tests cannot see this, because the filter runs inside the vendor's processor.
- *The service name.* `setup_tracing()` builds the `TracerProvider` with
  `service.name = pm-intelligence-engine` and hands it to the client. A provider's resource
  is fixed at construction, so this cannot be added afterwards.

## Ambiguous S2K job recovery

S2K workers persist `inference_state=started` and `inference_started_at` before
external inference. A failure or expired lease after that boundary fences the
job as `state=exhausted`, `inference_state=terminal_unknown`; it never queues
another call. Completed analysis changes the inference state to `complete`.
Expired historical scoped-candidate jobs are fenced conservatively even when
their older payload lacks the marker. Generic pre-call leases retain recovery.
These fields live in the existing job JSON, requiring no schema migration.

After verifying the original worker/bridge process is gone and its lease has
expired, use authenticated `POST /insight-jobs/{job_id}/reconcile-unknown` with
a JSON `reason` and `X-S2K-Reconciliation-Token`. This uses the existing dedicated
`S2K_RECONCILIATION_TOKEN` and server-owned `S2K_RECONCILIATION_OPERATOR_ID`.
The endpoint rejects active leases and completed jobs and records the original
operator, reason, prior state, and time in the job. Repeating reconciliation
preserves that first record. It does not replay inference, create an Insight,
send a notification, release a reservation, or assert zero provider usage.
The Engine checks lease/state eligibility; checking process liveness is the
operator's prerequisite. Preserve uncertain billing and source evidence for review.

## macOS permissions

This service needs no macOS privacy grants.

## Repository layout

```text
app/       FastAPI routes, stages, models, storage, and LLM adapters
eval/      Regression scenarios and quality rubrics
tests/     Unit and integration tests
docs/      API, architecture, and design contracts
```

## License

MIT — see [LICENSE](LICENSE).

### S2K worker lease and enclosing deadlines

S2K workers extend their active job lease at the inference-start transaction from the bridge instance's enforced completion
bound. Analysis and knowledge judgment each allow an initial completion and two
JSON repairs: with a 210-second completion bound, the lease is
`2 * 3 * 210 + 60 = 1320` seconds. The extra minute covers context preparation and
saving. Generic, scoped Candidate, and evidence-backfill workers use this same
calculation. Initial claims still last 120 seconds; expired claims cannot be
revived. Other providers and direct storage claims keep the 120-second default.
An expired lease after inference starts remains ambiguous and is fenced from
automatic replay. This change grants neither new calls nor spending allowance.

A longer lease does not extend an HTTP caller or the Hermes scheduler. The installed
supplier's 330-second triage HTTP limit, 900-second supplier process limit,
600-second worker HTTP limit, and ops profile's 900-second cron script limit
must be reconciled before declaring the full intake deadline chain ready for
cutover. No scheduler or caller change is included here.
