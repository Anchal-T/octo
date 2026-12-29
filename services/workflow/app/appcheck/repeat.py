"""Do again what people do in an app, and when it stops working, find out why.

A step that fails proves nothing: the button may have been renamed. So a failure is
repeated, tried on the commit where it last worked, and narrowed down to the commit
that broke it. Only then is a model asked. If everything works, none is.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agentteam_contracts import (
    AppCheckResult,
    AppFinding,
    AppJourney,
    AppJourneyOutcome,
)

from ..roles import StepJournal
from ..sandbox import Sandbox
from .bench import REPLAYS, AppBench, PatchError, describe_step
from .explore import (
    Controls,
    ModelStopped,
    control_names,
    judge,
    record,
    shorten,
    try_goal,
)
from .history import History
from .repair import Unfinished, repair
from .run import FindOffer, Limits, OpenPr, journey_from, plain, pr_body
from .story import Story

SEARCH_BUILDS = 5  # for the whole check, however many journeys broke


@dataclass
class _Broken:
    """One journey that stopped working, and what is known about why."""

    journey: AppJourney
    number: int  # as the story tells it
    first: dict[str, Any]  # how the first replay ended
    proof: dict[str, Any] = field(default_factory=dict)
    suspects: list[str] = field(default_factory=list)
    note: str = ""  # what octo could not prove
    controlled: bool = False  # it was seen working on the old commit just now


def _stopped_at(journey: AppJourney, result: dict[str, Any]) -> str:
    if "stuck" in result:
        return shorten(describe_step(journey.steps[result["stuck"]]), 300)
    return shorten(result.get("error"), 300)


def _same_failure(one: dict[str, Any], other: dict[str, Any]) -> bool:
    return (one.get("stuck"), one.get("failed")) == (other.get("stuck"), other.get("failed"))


def _proof_of(journey: AppJourney) -> list[dict[str, Any]]:
    """The end of a journey that shows it worked: from its last reload on, or its last checks."""
    steps = journey.steps
    start = len(steps)
    while start and steps[start - 1]["action"] == "check":
        start -= 1
    for index in range(len(steps) - 1, 0, -1):
        if steps[index]["action"] in {"reload", "goto"}:
            start = min(start, index)
            break
    return [*steps[start:], *({"action": "check", "check": check} for check in journey.checks)]


def _short(sha: str) -> str:
    return sha[:7]


async def run_app_repeat(
    *,
    journal: StepJournal,
    bench: AppBench,
    bench_at: Callable[[str], AppBench],
    history: History,
    sandbox: Callable[[str], Sandbox],
    run_id: str,
    repo: str,
    journeys: list[AppJourney],
    commit: str,
    pull_request: int | None,
    may_ask_models: bool,
    limits: Limits,
    open_pr: OpenPr,
    find_offer: FindOffer | None = None,
    on_stage: Callable[[str], None] = lambda _stage: None,
    story: Story | None = None,
) -> AppCheckResult:
    story = story or Story()
    findings: list[AppFinding] = []
    outcomes: dict[str, AppJourneyOutcome] = {}
    benches: dict[str, AppBench] = {}
    started: dict[str, bool] = {}  # does that commit's app start
    builds = 0
    title: str | None = None
    current = ""

    def result(status: str, reason: str | None = None) -> AppCheckResult:
        done = [outcomes[item.id] for item in journeys if item.id in outcomes]
        return AppCheckResult(
            run_id=run_id, repo=repo, kind="repeat", status=status, reason=reason and reason[:2500], commit=commit,
            commit_title=title, goals_tried=[item.goal for item in journeys], findings=findings, outcomes=done,
            flows_working=sum(item.outcome in {"works", "changed"} for item in done),
        )

    async def enter(stage: str) -> None:
        nonlocal current
        if stage != current:
            current = stage
            on_stage(stage)
            await story.add("stage", stage)

    def settle(journey: AppJourney, outcome: str, **extra: Any) -> None:
        for key in ("reason", "step"):
            if extra.get(key):
                extra[key] = shorten(extra[key], 600 if key == "reason" else 300)
        outcomes[journey.id] = AppJourneyOutcome(journey_id=journey.id, outcome=outcome, **extra)

    def failed(journey: AppJourney, error: Exception) -> None:
        if getattr(error, "status_code", None) == 409:  # the run was cancelled
            raise error
        settle(journey, "not_tried", reason="octo hit a problem of its own")

    async def about(sha: str) -> dict[str, str] | None:
        try:
            return await journal.run_step(f"about:{sha}", history.about, sha)
        except Exception as error:
            if getattr(error, "status_code", None) == 409:
                raise
            return None

    async def named(sha: str) -> str:
        said = await about(sha)
        return f"{_short(sha)} ({plain(said['title'])})" if said and said["title"] else _short(sha)

    async def start(sha: str) -> bool:
        """Build and start another commit's app, once."""
        if sha not in started:
            benches[sha] = bench_at(sha)

            def prepare() -> dict[str, Any]:
                try:
                    return benches[sha].prepare()
                except (PatchError, OSError) as error:  # the commit is not on this machine
                    return {"error": str(error)[:500]}

            started[sha] = "error" not in await journal.run_step(f"prepare:{sha}", prepare)
        return started[sha]

    async def replay_at(sha: str, name: str, journey: AppJourney) -> dict[str, Any] | None:
        """None if that commit's app can't be used, so it says nothing either way."""
        if not await start(sha):
            return None
        again = await journal.run_step(
            f"{name}:{sha}:{journey.id}", benches[sha].replay, steps=journey.steps, checks=journey.checks
        )
        await asyncio.to_thread(benches[sha].rest)
        return None if "lost" in again else again

    async def old_commit() -> str | None:
        """The newest commit something is known to have worked on."""
        if pull_request is not None:
            return await journal.run_step("parent", history.parent, commit)
        worked = list(dict.fromkeys(item.worked_at for item in journeys if item.worked_at))
        nearest: tuple[int, str] | None = None
        for number, sha in enumerate(worked):
            line = await journal.run_step(f"between:newest:{number}", history.between, sha, commit)
            if line is not None and (nearest is None or len(line) < nearest[0]):
                nearest = (len(line), sha)
        return nearest[1] if nearest else next(iter(worked), None)

    async def control(item: _Broken) -> str | None:
        """Try it on the commit it worked on. Returns why it is not the code's fault."""
        journey = item.journey
        old = (
            await journal.run_step("parent", history.parent, commit)
            if pull_request is not None else journey.worked_at
        )
        again = await replay_at(old, "control", journey) if old else None
        if again is None:
            item.note = "octo couldn't try it on the older commit, so it can't be sure the code is the cause"
            return None
        if again.get("ok"):
            item.controlled = True
            return None
        if pull_request is not None:
            return "It already fails without this pull request"
        return f"It fails on {_short(old)} too, where it worked before, so the code is not the cause"

    async def search(item: _Broken) -> None:
        """Halve the commits between where it worked and here."""
        nonlocal builds
        line = await journal.run_step(
            f"between:{item.journey.id}", history.between, item.journey.worked_at, commit
        )
        if not line:
            item.note = "octo doesn't have the commits in between, so it can't name one"
            return
        low, high = -1, len(line) - 1  # works at `low` (-1 is where it worked), fails at `high`
        unknown: set[int] = set()
        while True:
            # A commit that is already built costs nothing more.
            open_ = [
                index for index in range(low + 1, high)
                if index not in unknown and (line[index] in started or builds < SEARCH_BUILDS)
            ]
            if not open_:
                break
            middle = min(open_, key=lambda index: (abs(2 * index - low - high), index))
            builds += line[middle] not in started
            again = await replay_at(line[middle], "probe", item.journey)
            if again is not None and again.get("ok"):
                low = middle
            elif again is not None and _same_failure(again, item.proof):
                high = middle
            else:  # it didn't start, or something else was wrong with it
                unknown.add(middle)
        suspects = line[low + 1 : high + 1]
        # A cut-off list would claim the cause is in it, so past the limit octo names none.
        item.suspects = suspects if len(suspects) <= 50 else []

    async def explain(item: _Broken, app: dict[str, Any]) -> tuple[str, str]:
        """Ask models whether it moved, was taken away or broke. Returns the outcome and why."""
        journey, number = item.journey, item.number
        broken, worked = await try_goal(
            journal, bench, run_id, number - 1, journey.goal, turns=limits.turns, cap=limits.reproducer_cap,
            controls=Controls(), story=story,
        )
        moved: list[dict[str, Any]] | None = None

        def learn(steps: list[dict[str, Any]]) -> tuple[str, str]:
            learned = journey_from(journey.goal, steps, [], commit if pull_request is None else None, journey.name)
            settle(journey, "changed", reason="It still works, but another way now", learned=learned)
            return "changed", ""

        if worked and not broken:
            # A new way must end with what proved the old one, or a weaker one could hide the break.
            ending = _proof_of(journey)
            whole = worked if worked[-len(ending):] == ending else [*worked, *ending]
            again = await journal.run_step(f"learn:{journey.id}", bench.replay, steps=whole, checks=[])
            if again.get("ok"):
                return learn(whole)
            again = await journal.run_step(f"learn:{journey.id}:alone", bench.replay, steps=worked, checks=[])
            moved = worked if again.get("ok") else None
        finding = _finding(item)
        source = await journal.run_step(f"source:{finding['id']}", bench.mentions, names=control_names(finding))
        # One commit to blame: the judge sees what it changed. On a pull request that is the whole change.
        cause = item.suspects[0] if len(item.suspects) == 1 else None
        if pull_request is not None and item.controlled:
            cause = commit
        verdict, reason, _ = await judge(
            journal, run_id, finding, item.proof, source=source["text"], notes=app["notes"], cap=limits.tester_cap,
            change=await about(cause) if cause else None, repeat=True,
        )
        await story.add("decided", reason, finding_id=finding["id"],
                        outcome={"bug": "bug", "unfinished": "unfinished"}.get(verdict, "not_a_bug"))
        await record(
            journal, run_id, f"finding:{finding['id']}", "app_finding",
            {"finding": finding, "error": item.proof["error"], "is_bug": verdict == "bug", "verdict": verdict,
             "reason": reason},
        )
        if moved and verdict in {"not_a_bug", "removed"}:
            return learn(moved)  # the old proof is out of date, and that was meant
        return {"bug": "broke", "removed": "removed"}.get(verdict, "unexplained"), reason

    def _finding(item: _Broken) -> dict[str, Any]:
        journey = item.journey
        # The same break keeps its id until it works again, so it gets one pull request.
        number = hashlib.sha256(f"repeat|{journey.id}|{journey.worked_at}".encode()).hexdigest()[:16]
        return {
            "id": number,
            "goal": journey.goal,
            "title": shorten(f"“{journey.name or shorten(journey.goal, 60)}” stopped working", 120),
            "expected": f"It works as it did on {_short(journey.worked_at or commit)}",
            "actual": shorten(item.proof["error"], 400),
            "steps": journey.steps,
            "checks": journey.checks,
        }

    def public(finding: dict[str, Any], status: str, **extra: Any) -> None:
        findings.append(AppFinding(
            id=finding["id"], title=finding["title"], goal=finding["goal"],
            steps=[describe_step(step) for step in finding["steps"]], expected=finding["expected"],
            actual=finding["actual"], status=status, **extra,
        ))

    async def since(item: _Broken) -> str:
        said = f"It worked until {await named(item.journey.worked_at)}."  # type: ignore[arg-type]
        if len(item.suspects) == 1:
            said += f" It broke in {await named(item.suspects[0])}."
        elif item.suspects:
            said += f" It broke somewhere in these {len(item.suspects)} commits."
        return said

    async def fix_broken(broke: list[_Broken], app: dict[str, Any]) -> None:
        guards: list[list[dict[str, Any]]] = []
        for journey in journeys:
            outcome = outcomes.get(journey.id)
            if outcome and outcome.outcome == "works":
                guards.append(
                    [*journey.steps, *({"action": "check", "check": check} for check in journey.checks)]
                )
            elif outcome and outcome.learned:
                guards.append(outcome.learned.steps)
        tried = 0
        offered: list[tuple[str, str]] = []
        for item in broke:
            finding = _finding(item)
            try:
                if pull_request is not None:
                    public(finding, "confirmed")
                    continue
                offer = await find_offer(finding) if find_offer else None
                if offer:
                    public(finding, "confirmed", reason="octo already offered a fix for this", **offer)
                    continue
                tried += 1
                if tried > limits.fixes:
                    public(finding, "confirmed", reason="left for the next check")
                    continue
                await enter("fixing")
                await story.add("fixing", finding["title"], finding_id=finding["id"])
                fix = await repair(
                    journal=journal, bench=bench, sandbox=sandbox, run_id=run_id, repo=repo, app=app,
                    finding=finding, proof=item.proof, healthy=guards, turns=limits.fix_turns,
                    fixer_cap=limits.fixer_cap, tester_cap=limits.tester_cap, cmd_timeout_s=limits.cmd_timeout_s,
                    pictures=story.told,
                )
                if isinstance(fix, str):
                    public(finding, "confirmed", reason=fix)
                    continue
                if isinstance(fix, Unfinished):
                    await story.add("decided", fix.question, finding_id=finding["id"], outcome="unfinished")
                    public(finding, "unfinished", reason=fix.reason, question=fix.question)
                    continue
                await story.add("fixed", fix.summary, finding_id=finding["id"], picture=fix.picture, detail=fix.patch)
                fits = {"ok": True}
                if offered:
                    fits = await journal.run_step(
                        f"merges:{finding['id']}", bench.merges, patch=fix.patch,
                        others=[patch for _, patch in offered],
                    )
                if not fits["ok"]:
                    public(
                        finding, "confirmed", patch=fix.patch[:200_000],
                        reason=f"octo has a fix, but it changes the same lines as the one for “{offered[0][0]}”. "
                        "Merge that one, then check again",
                    )
                    continue
                offered.append((finding["title"], fix.patch))
                body = pr_body(run_id, finding, item.proof, fix, guards, await since(item))
                opened = await open_pr(finding, fix, body)
                public(finding, "fixed", **{"reason": fix.summary, "patch": fix.patch[:200_000], **opened})
            except ModelStopped as stopped:
                public(finding, "confirmed", reason=f"the model stopped answering ({stopped.outcome.outcome})")
            except Exception as error:
                if getattr(error, "status_code", None) == 409:
                    raise
                public(finding, "confirmed", reason="octo could not make a fix this time")

    async def everything() -> AppCheckResult:
        nonlocal title
        await enter("repeating")
        said = await about(commit)
        title = shorten(said["title"], 120) or None if said else None
        app = await journal.run_step("prepare", bench.prepare)
        if "error" in app:
            old = await old_commit()
            if old and await start(old):
                # Once can be a bad moment, such as a download that failed.
                if await start(commit):
                    return result("could_not_start", "It did not start at first and did later, so octo stopped here")
                return result("could_not_start", f"Your app started at {_short(old)} and doesn't now. {app['error']}")
            return result("could_not_start", app["error"])
        await story.add("app", f"{app['kind']} app, {len(app['files'])} files")

        broke: list[_Broken] = []
        new: list[_Broken] = []
        for number, journey in enumerate(journeys, 1):
            try:
                await story.add("goal", journey.goal, goal=number)
                first = await journal.run_step(
                    f"repeat:{journey.id}", bench.replay, steps=journey.steps, checks=journey.checks
                )
                ok = bool(first.get("ok"))
                await story.add(
                    "goal_end", "", goal=number, photo=bench.picture,
                    outcome="works" if ok else "failed",
                )
                if ok:
                    settle(journey, "works")
                elif "lost" in first:
                    settle(journey, "not_tried", reason="the app stopped answering")
                elif journey.worked_at is None:
                    settle(journey, "waiting", step=_stopped_at(journey, first))
                elif journey.broken and pull_request is not None:
                    settle(journey, "stale", step=_stopped_at(journey, first),
                           reason="It already fails without this pull request")
                elif journey.broken:
                    # Looked into when it first broke.
                    settle(journey, "broke", step=_stopped_at(journey, first), suspects=journey.suspects,
                           finding_id=journey.finding_id)
                else:
                    new.append(_Broken(journey, number, first))
            except Exception as error:  # noqa: BLE001 - one journey must not lose the others
                failed(journey, error)

        explain_these: list[_Broken] = []
        for item in new:
            journey = item.journey
            try:
                await enter("confirming")
                proof = await journal.run_step(
                    f"confirm:{journey.id}", bench.confirm, steps=journey.steps, checks=journey.checks, stuck=True
                )
                if "lost" in proof:
                    settle(journey, "not_tried", reason="the app stopped answering")
                    continue
                how = "stuck" if "stuck" in item.first else "failed"
                if not proof["confirmed"] or proof.get(how) != item.first[how]:
                    settle(journey, "unsteady", step=_stopped_at(journey, item.first),
                           reason="It does not end the same way every time")
                    continue
                item.proof = {"logs": "", "text": "", **proof}
                await story.add("repeated", f"tried it {REPLAYS} more times on a fresh copy, same result",
                                goal=item.number, photo=bench.picture)
                why_not = await control(item)
                if why_not:
                    settle(journey, "stale", step=_stopped_at(journey, proof), reason=why_not)
                    continue
                if pull_request is None and item.controlled:
                    await enter("searching")
                    await search(item)
                explain_these.append(item)
            except Exception as error:  # noqa: BLE001 - one journey must not lose the others
                failed(journey, error)

        stopped = "" if may_ask_models else "octo couldn't look into the cause this time"
        for item in explain_these:
            journey = item.journey
            where = _stopped_at(journey, item.proof)
            outcome, why, unasked = "unexplained", stopped, bool(stopped)
            if pull_request is not None and not item.controlled:
                why, unasked = "", False  # not seen working without the pull request, so it is not blamed
            elif not stopped:
                try:
                    outcome, why = await explain(item, app)
                except ModelStopped as error:
                    stopped = why = (
                        f"octo couldn't look into the cause: the model stopped answering ({error.outcome.outcome})"
                    )
                    unasked = True
                except Exception as error:
                    if getattr(error, "status_code", None) == 409:
                        raise
                    why, unasked = "octo couldn't look into the cause this time", True
            if outcome == "changed":
                continue
            cause = "This pull request is the cause" if pull_request is not None and item.controlled else ""
            settle(
                journey, outcome, step=where, reason=". ".join(filter(None, [cause, item.note, why])),
                suspects=item.suspects, unasked=unasked and item.controlled,
                finding_id=_finding(item)["id"] if outcome == "broke" else None,
            )
            if outcome == "broke":
                broke.append(item)

        if broke:
            await fix_broken(broke, app)
        await enter("done")
        return result("completed", stopped or None)

    try:
        return await everything()
    finally:
        for other in benches.values():
            await asyncio.to_thread(other.close)
