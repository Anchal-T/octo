---
date: 2026-11-15
tags: [agent-team, service, workflow]
aliases: [Agent Team Workflow Service]
---

# Workflow service: issue-scoped fact retrieval

Before each reproducer/fixer call, the existing journaled fact-query step now includes explicit issue references found in the current issue title/body: `#number` in the current repo, `owner/repo#number`, and GitHub issue URLs. It also includes the current issue when its identity is `gh-<repo_id>-<number>`. References are canonicalized and deduplicated, with at most 100 sent to Memory. Issue numbers are not inferred from prose or symbol names.

Memory applies the existing ancestry and expiry filters. Workflow retains confidence decay, the 15-fact bound and deterministic fact-read events. All `user_report` facts render inside the untrusted quoted block, even if a legacy row has taint below 2. Query results remain journaled, and empty results preserve existing prompts. Model-pool configuration is described below.

Related: [Memory](Memory.md), [locked P1 plan](../plans/P1-memory-wiring.md). HTTP routes are documented by [OpenAPI](http://localhost:8002/docs).

The PR evidence payload includes deduplicated `fact_ids_injected` and
`fact_ids_cited` from the persisted reproducer/fixer run records returned by
Memory. GitHub renders each list separately, with “None recorded” for an empty
list. Empty lists do not imply that retrieval was disabled. Older evidence
requests and claim-bearing `cited_facts` remain supported.

## Model provider pools

Groq remains the default pool for all four current roles, preserving the existing
`GROQ_*` settings, request IDs, and pool label when no new configuration is set.
Set `TRIAGER_POOL`, `REPRODUCER_POOL`, `FIXER_POOL`, or `TESTER_POOL` to route a
role to another configured pool; each role keeps its existing `*_MODEL` pin.
Additional named pools are read from the TOML file named by `MODEL_POOLS_FILE`.
A pool entry declares `base_url`, `key_env`, `allowed_models`, optional
`reset_tz`, optional `rpm`/`rpd`/`tpm`/`tpd` limits, and optional `extra_fields`.
Omitted limits are not enforced. Put secret values only in their named
environment variables (Compose can load an optional `MODEL_POOLS_ENV_FILE`);
TOML stores the environment-variable name, not the key. A selected non-Groq pool
with a missing key fails before the request is sent.

Every configured pool host must be HTTPS and included in `MODELS_FREE_HOSTS`,
which still defaults to Groq only. A pool's credential is sent only to its own
host, redirects are disabled, and there is no automatic pool or model failover.
The built-in Groq pool keeps its existing lock file name; each other pool has an
independent lock. Pool names are persisted as provider labels in outcomes and
ledger rows. Groq request IDs retain their previous derivation; non-Groq request
IDs also bind the pool endpoint, adapter, and extra request fields. Refused
requests count against external-pool limits, while Groq's existing accounting is
unchanged. OpenRouter entries use `adapter = "openrouter"` and require model
ids ending in `:free`. OpenRouter's initial `reset_tz = "UTC"` is unverified;
limits and provider error formats should be confirmed before enabling live use.

Example `model-pools.toml` entry (the key itself belongs in `OPENROUTER_API_KEY`):

```toml
[pools.openrouter]
base_url = "https://openrouter.ai/api/v1"
key_env = "OPENROUTER_API_KEY"
adapter = "openrouter"
allowed_models = ["meta/muse-ember-1.1:free"]
reset_tz = "UTC" # unverified for this pool
extra_fields = { provider = { allow_fallbacks = false } }

[pools.openrouter.limits]
rpm = 20
```

A pool may also leave sampling fields out for specific models with an optional
`omit_sampling` table (model id to field names). Keys must be in that pool's
`allowed_models`; values are non-empty arrays drawn from `temperature`, `top_p`,
and `seed` (`max_tokens` is always sent). Omitted fields are removed from the
request body, the stored `sampling_json`, and the request identity, so requests
for models without an entry are unchanged. Example (test values):

```toml
[pools.neon.omit_sampling]
"gemini-helium" = ["temperature"]
```

Neon AI Gateway pools opt in with `adapter = "neon"`; the host is not
auto-detected. The adapter reads Neon's flat HTTP 429
`{"error_code": "REQUEST_LIMIT_EXCEEDED", ...}` account blocks. A daily spend
limit with a `Retry-After` header becomes `quota_exhausted` with scope
`day_tokens` (the contract has no spend scope). A credit block
(`unavailable_reason = "credits_required"`) fails at once as
`provider_credits_required`, and any other `REQUEST_LIMIT_EXCEEDED` without
`Retry-After` fails as `provider_limit_blocked`; neither is retried in-call.
Those failures are not replayed as the stored result for the request ID, so a
later call reaches the provider again once the account is fixed. Per-minute
token blocks with `Retry-After` keep the short-throttle path.

## Provider-specific tool-call errors

Provider response quirks live in per-pool adapters. The Groq adapter continues to
distinguish HTTP 400 `tool_use_failed` responses whose message reports a
tool-call validation failure. The reproducer and fixer retry that same turn at
most twice on the pinned model. Other HTTP 400 responses remain terminal. Each
retry appends only a short corrective user message; failed generations are
never added to prompt history. The provider-error sanitizer redacts every
configured pool credential and bounds the stored body to 2 KiB;
`ModelOutcome.provider_error_body` preserves it, while `reason` holds the short
correction.

Each retry has a distinct deterministic model step and request identity, plus a
journaled `tool_call_retry` event containing the run, turn, retry number, failed
request ID, pinned model, sanitized reason and body. Successful run records include
these event IDs. Replaying the workflow reuses the journaled calls and events.
Exhausting the two retries terminates the run; it does not become a quota wait.

These repo notes follow Anchal's read-only-vault instruction for this work.

Back to [[Agent Team - Overview]].

## V4 observation collection (2026-12-11)

`POST /v1/apps/observations/collect` is a plain HTTP route outside Restate that calls no model. It sanitizes raw log text to a line count (`str.splitlines()` universal-newline semantics) with taint 2, then forwards structured health, process (`started`/`exited`/`restarted`), HTTP (cold/warm; `status_code=null` means no response), and `external_blocked` samples to Memory. Collections are capped at 64 items and log text at 4096 characters per item; over either limit rejects the whole request with HTTP 422. A `collected_at` that cannot be represented in UTC is also HTTP 422. Memory errors map as: 409 conflict, 503 unavailable (including transport failures), otherwise 502. Canonical notes live in the vault (`Docs/Services/Workflow.md`); see AGENTS.md §1.1.

Back to [[Agent Team - Overview]].
