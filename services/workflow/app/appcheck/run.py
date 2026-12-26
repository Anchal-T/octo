"""One check of one app: use it, prove what is broken, fix it, offer the fix."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from agentteam_contracts import AppCheckResult, AppFinding

from ..roles import StepJournal
from ..sandbox import Sandbox
from .bench import EVENT_CHECKS, REPLAYS, AppBench, describe_check, describe_step
from .explore import (
    FOUND_LIMIT,
    Cap,
    Controls,
    ModelStopped,
    judge,
    plan_goals,
    record,
    survey_findings,
    try_goal,
)
from .repair import Fix, repair

# Order of repair: crashes and lost data matter more than a missing picture.
_ORDER = {"no_server_error": 0, "text": 1, "no_text": 1, "url": 1, "no_missing_page": 2, "no_script_error": 3, "no_broken_image": 4}

FindOffer = Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]]
OpenPr = Callable[[dict[str, Any], Fix, str], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Limits:
    goals: int = 4
    turns: int = 14
    fixes: int = 2
    fix_turns: int = 12
    cmd_timeout_s: float = 60.0
    reproducer_cap: Cap = field(default_factory=lambda: Cap(5500))
    fixer_cap: Cap = field(default_factory=lambda: Cap(5500))
    tester_cap: Cap = field(default_factory=lambda: Cap(5500))


def _public(finding: dict[str, Any], status: str, **extra: Any) -> AppFinding:
    return AppFinding(
        id=finding["id"],
        title=finding["title"],
        goal=finding["goal"],
        steps=[describe_step(step) for step in finding["steps"]],
        expected=finding["expected"],
        actual=finding["actual"],
        status=status,
        **extra,
    )


async def run_app_check(
    *,
    journal: StepJournal,
    bench: AppBench,
    sandbox: Callable[[str], Sandbox],
    run_id: str,
    repo: str,
    flows: list[str],
    limits: Limits,
    open_pr: OpenPr,
    find_offer: FindOffer | None = None,
    on_stage: Callable[[str], None] = lambda _stage: None,
) -> AppCheckResult:
    findings: list[AppFinding] = []
    goals: list[str] = []
    healthy: list[list[dict[str, Any]]] = []
    pages = 0

    def result(status: str, reason: str | None = None, **extra: Any) -> AppCheckResult:
        return AppCheckResult(
            run_id=run_id, repo=repo, status=status, reason=reason, pages_seen=pages,
            goals_tried=goals, flows_working=len(healthy), findings=findings, **extra,
        )

    try:
        on_stage("starting_app")
        app = await journal.run_step("prepare", bench.prepare)
        if "error" in app:
            return result("could_not_start", app["error"])
        app["flows"] = [*flows, *app["flows"]]

        on_stage("using_app")
        survey = await journal.run_step("survey", bench.survey)
        pages = len(survey["pages"])
        planned = await plan_goals(
            journal, run_id, app, survey, limit=max(limits.goals, len(app["flows"])), cap=limits.reproducer_cap
        )
        found = survey_findings(survey)
        controls = Controls()

        async def pursue(goal: str) -> None:
            goals.append(goal)
            broken, worked = await try_goal(
                journal, bench, run_id, len(goals) - 1, goal, turns=limits.turns, cap=limits.reproducer_cap,
                controls=controls,
            )
            found.extend(broken)
            if worked:
                healthy.append(worked)

        try:
            for goal in planned:
                await pursue(goal)
            leftover = controls.leftover_goal()
            if leftover:
                await pursue(leftover)
        except ModelStopped as stopped:
            # A bug that was already found is still worth confirming and fixing.
            if stopped.outcome.outcome != "failed" or not found:
                raise

        on_stage("confirming")
        found = list({item["id"]: item for item in reversed(found)}.values())
        found.sort(key=lambda item: (_ORDER[item["checks"][0]["kind"]], item["id"]))
        confirmed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for finding in found[:FOUND_LIMIT]:
            proof = await journal.run_step(
                f"confirm:{finding['id']}", bench.confirm, steps=finding["steps"], checks=finding["checks"]
            )
            if not proof["confirmed"]:
                findings.append(_public(finding, "not_repeatable"))
                continue
            real, reason = await judge(journal, run_id, finding, proof, cap=limits.tester_cap)
            await record(
                journal, run_id, f"finding:{finding['id']}", "app_finding",
                {"finding": finding, "error": proof["error"], "is_bug": real, "reason": reason},
            )
            if real:
                confirmed.append((finding, proof))
            else:
                findings.append(_public(finding, "not_a_bug", reason=reason))
        # A flow only guards a fix if it works from an empty app every time.
        guards = []
        for number, flow in enumerate(healthy if confirmed else []):
            again = await journal.run_step(f"guard:{number}", bench.replay, steps=flow, checks=[])
            if again.get("ok"):
                guards.append(flow)

        on_stage("fixing")
        tried = 0
        for finding, proof in confirmed:
            # Its owner may be working on that PR, or may have said no by closing it.
            offer = await find_offer(finding) if find_offer else None
            if offer:
                findings.append(_public(finding, "confirmed", reason="octo already offered a fix for this", **offer))
                continue
            tried += 1
            if tried > limits.fixes:
                findings.append(_public(finding, "confirmed", reason="left for the next check"))
                continue
            fix = await repair(
                journal=journal, bench=bench, sandbox=sandbox, run_id=run_id, repo=repo, app=app,
                finding=finding, proof=proof, healthy=guards, turns=limits.fix_turns,
                fixer_cap=limits.fixer_cap, tester_cap=limits.tester_cap, cmd_timeout_s=limits.cmd_timeout_s,
            )
            if isinstance(fix, str):
                findings.append(_public(finding, "confirmed", reason=fix))
                continue
            opened = await open_pr(finding, fix, pr_body(run_id, finding, proof, fix, guards))
            findings.append(_public(finding, "fixed", **{"reason": fix.summary, "patch": fix.patch[:200_000], **opened}))
    except ModelStopped as stopped:
        outcome = stopped.outcome
        status = outcome.outcome if outcome.outcome in {"quota_exhausted", "throttled"} else "failed"
        return result(status, f"the model stopped answering ({outcome.outcome})", retry_at=outcome.retry_at)
    on_stage("done")
    return result("completed")


def pr_body(run_id: str, finding: dict[str, Any], proof: dict[str, Any], fix: Fix, guards: list[Any]) -> str:
    def plain(text: str) -> str:
        # The app and the model wrote these, so no markup, links or @mentions.
        return "`" + " ".join(text.split()).replace("`", "'") + "`" if text else ""

    steps = "\n".join(f"{number}. {plain(describe_step(step))}" for number, step in enumerate(finding["steps"], 1))
    checks = " and ".join(describe_check(check) for check in finding["checks"])
    others = "1 other thing octo did in the app still works" if len(guards) == 1 else f"{len(guards)} other things octo did in the app still work"
    kept = f"- {others}\n" if guards else ""
    how = (
        "" if finding["checks"][0]["kind"] in EVENT_CHECKS
        else "- What the app should show is octo's judgement, so check that you agree\n"
    )
    return (
        "octo used this app and found something that doesn't work. No one reported it.\n\n"
        f"**What octo did**\n\n{steps}\n\n"
        f"**Expected:** {plain(finding['expected'])}\n\n**What happened:** {plain(finding['actual'])}\n\n"
        f"**The fix:** {plain(fix.summary)}\n\n"
        "**Proof**\n\n"
        f"- Before: failed {REPLAYS} out of {REPLAYS} times, each on a fresh copy of the app ({plain(proof['error'])})\n"
        f"- After: the same steps work, and {plain(checks)}\n{kept}{how}"
        "- octo did not run this project's own tests\n\n"
        f"Nothing changes until you merge this. Run `{run_id}`."
    )
