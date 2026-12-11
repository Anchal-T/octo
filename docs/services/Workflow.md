---
date: 2026-11-15
tags: [agent-team, service, workflow]
aliases: [Agent Team Workflow Service]
---

# Workflow service: issue-scoped fact retrieval

Before each reproducer/fixer call, the existing journaled fact-query step now includes explicit issue references found in the current issue title/body: `#number` in the current repo, `owner/repo#number`, and GitHub issue URLs. It also includes the current issue when its identity is `gh-<repo_id>-<number>`. References are canonicalized and deduplicated, with at most 100 sent to Memory. Issue numbers are not inferred from prose or symbol names.

Memory applies the existing ancestry and expiry filters. Workflow retains confidence decay, the 15-fact bound and deterministic fact-read events. All `user_report` facts render inside the untrusted quoted block, even if a legacy row has taint below 2. Query results remain journaled, and empty results preserve existing prompts. No new configuration is introduced.

Related: [Memory](Memory.md), [locked P1 plan](../plans/P1-memory-wiring.md). HTTP routes are documented by [OpenAPI](http://localhost:8002/docs).

The PR evidence payload includes deduplicated `fact_ids_injected` and
`fact_ids_cited` from the persisted reproducer/fixer run records returned by
Memory. GitHub renders each list separately, with “None recorded” for an empty
list. Empty lists do not imply that retrieval was disabled. Older evidence
requests and claim-bearing `cited_facts` remain supported.

## Invalid Groq tool calls

The model client distinguishes HTTP 400 `tool_use_failed` responses whose message
reports a tool-call validation failure. The reproducer and fixer retry that same
turn at most twice on the pinned model. Other HTTP 400 responses remain terminal.
Each retry appends only a short corrective user message; failed generations are
never added to prompt history. The existing provider-error sanitizer redacts
credentials and bounds the stored body to 2 KiB; `ModelOutcome.provider_error_body`
preserves it, while `reason` holds the short correction.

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
