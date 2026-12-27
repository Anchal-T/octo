"""Restate caretaker that admits coalesced per-app schedule slots.

This follows the existing failure-reconciler pattern: a Virtual Object
schedules the next tick with a delayed self-message and does not hold a
handler asleep. The 72-hour trial is not claimed here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import restate
from agentteam_common.scheduler import AppSchedule, admit_slot, mark_due, pause, resume

caretaker = restate.VirtualObject("AppCaretakerV1")
_INTERVAL = timedelta(minutes=5)


def _schedule_from_state(app_id: str, raw: dict[str, object] | None) -> AppSchedule:
    if not raw:
        return AppSchedule(app_id=app_id)
    return AppSchedule(
        app_id=app_id,
        paused=bool(raw.get("paused")),
        generation=int(raw.get("generation") or 1),
        daily_tasks=int(raw.get("daily_tasks") or 0),
        day=str(raw.get("day") or ""),
        open_prs=int(raw.get("open_prs") or 0),
        due_slots=list(raw.get("due_slots") or []),
        started_slots=list(raw.get("started_slots") or []),
        coalesced_slots=list(raw.get("coalesced_slots") or []),
    )


def _schedule_to_state(schedule: AppSchedule) -> dict[str, object]:
    return {
        "paused": schedule.paused,
        "generation": schedule.generation,
        "daily_tasks": schedule.daily_tasks,
        "day": schedule.day,
        "open_prs": schedule.open_prs,
        "due_slots": list(schedule.due_slots),
        "started_slots": list(schedule.started_slots),
        "coalesced_slots": list(schedule.coalesced_slots),
    }


@caretaker.handler()
async def start(ctx: restate.ObjectContext, _: None) -> dict[str, object]:
    app_id = ctx.key()
    if await ctx.get("next_slot", type_hint=int) is None:
        ctx.object_send(
            tick, key=app_id, arg=0, idempotency_key=f"{app_id}:0"
        )
        ctx.set("next_slot", 0)
        ctx.set("schedule", _schedule_to_state(AppSchedule(app_id=app_id)))
    return {"app_id": app_id, "started": True}


@caretaker.handler()
async def mark(ctx: restate.ObjectContext, slot: str) -> dict[str, object]:
    schedule = _schedule_from_state(ctx.key(), await ctx.get("schedule"))
    mark_due(schedule, slot)
    ctx.set("schedule", _schedule_to_state(schedule))
    return {"app_id": ctx.key(), "due_slots": schedule.due_slots}


@caretaker.handler()
async def pause_app(ctx: restate.ObjectContext, _: None) -> dict[str, object]:
    schedule = _schedule_from_state(ctx.key(), await ctx.get("schedule"))
    pause(schedule)
    ctx.set("schedule", _schedule_to_state(schedule))
    return {"app_id": ctx.key(), "paused": True, "generation": schedule.generation}


@caretaker.handler()
async def resume_app(ctx: restate.ObjectContext, _: None) -> dict[str, object]:
    schedule = _schedule_from_state(ctx.key(), await ctx.get("schedule"))
    resume(schedule)
    ctx.set("schedule", _schedule_to_state(schedule))
    return {"app_id": ctx.key(), "paused": False, "generation": schedule.generation}


@caretaker.handler(ingress_private=True)
async def tick(ctx: restate.ObjectContext, slot: int) -> dict[str, object]:
    if await ctx.get("next_slot", type_hint=int) != slot:
        return {"ignored": True, "slot": slot}
    next_slot = slot + 1
    ctx.object_send(
        tick,
        key=ctx.key(),
        arg=next_slot,
        send_delay=_INTERVAL,
        idempotency_key=f"{ctx.key()}:{next_slot}",
    )
    ctx.set("next_slot", next_slot)
    schedule = _schedule_from_state(ctx.key(), await ctx.get("schedule"))
    admitted = []
    due_slots = sorted(schedule.due_slots)
    if due_slots:
        latest = due_slots[-1]
        today = datetime.fromtimestamp(await ctx.time(), UTC).date().isoformat()
        result = admit_slot(
            schedule, latest, generation=schedule.generation, day=today
        )
        admitted.append({"slot": latest, "result": result})
    ctx.set("schedule", _schedule_to_state(schedule))
    return {
        "app_id": ctx.key(),
        "slot": slot,
        "admitted": admitted,
        "paused": schedule.paused,
    }
