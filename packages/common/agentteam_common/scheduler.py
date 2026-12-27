"""Bounded per-app schedule slots with coalescing, pause, and caps.

D2/D8/D10 recommendations, not owner decisions: laptop runner with explicit
missed coverage; one active app stack; persist compact receipts. A 72-hour
caretaker trial is an exit check this module does not claim to have run.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AppSchedule:
    app_id: str
    paused: bool = False
    generation: int = 1
    daily_tasks: int = 0
    day: str = ""  # the UTC day `daily_tasks` counts
    open_prs: int = 0
    max_tasks_per_day: int = 3
    max_open_prs: int = 1
    due_slots: list[str] = field(default_factory=list)
    started_slots: list[str] = field(default_factory=list)
    coalesced_slots: list[str] = field(default_factory=list)


def mark_due(schedule: AppSchedule, slot: str) -> None:
    if slot not in schedule.due_slots:
        schedule.due_slots.append(slot)


def admit_slot(
    schedule: AppSchedule, slot: str, *, generation: int, day: str | None = None
) -> str:
    if day is not None and day != schedule.day:
        schedule.day = day
        schedule.daily_tasks = 0
    if schedule.paused:
        return "paused"
    if generation != schedule.generation:
        return "stale-generation"
    if slot in schedule.started_slots or slot in schedule.coalesced_slots:
        return "duplicate"
    if schedule.daily_tasks >= schedule.max_tasks_per_day:
        return "task-cap"
    if schedule.open_prs >= schedule.max_open_prs:
        return "pr-cap"
    missed = [item for item in schedule.due_slots if item < slot]
    if missed:
        schedule.coalesced_slots.extend(missed)
        schedule.due_slots = [item for item in schedule.due_slots if item >= slot]
    schedule.started_slots.append(slot)
    schedule.daily_tasks += 1
    if slot in schedule.due_slots:
        schedule.due_slots.remove(slot)
    return "started"


def pause(schedule: AppSchedule) -> None:
    schedule.paused = True
    schedule.generation += 1


def resume(schedule: AppSchedule) -> None:
    schedule.paused = False
