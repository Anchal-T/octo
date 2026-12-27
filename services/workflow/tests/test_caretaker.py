from datetime import UTC, datetime, timedelta

import pytest

from services.workflow.app import caretaker as caretaker_mod


class FakeObjectContext:
    def __init__(self, key="demo"):
        self._key = key
        self.state = {}
        self.scheduled = []
        self.now = datetime(2026, 12, 23, 10, tzinfo=UTC)

    def key(self):
        return self._key

    async def time(self):
        return self.now.timestamp()

    async def get(self, key, *, type_hint=None):
        return self.state.get(key)

    def set(self, key, value):
        self.state[key] = value

    def object_send(self, handler, *, key, arg, send_delay=None, idempotency_key=None):
        self.scheduled.append((handler, key, arg, send_delay, idempotency_key))


@pytest.mark.anyio
async def test_caretaker_start_schedules_first_tick_and_pause_fences_admission():
    ctx = FakeObjectContext()
    started = await caretaker_mod.start(ctx, None)
    assert started["started"] is True
    assert ctx.scheduled[0][2] == 0
    await caretaker_mod.mark(ctx, "2026-12-23T10:00:00Z")
    await caretaker_mod.mark(ctx, "2026-12-23T10:05:00Z")
    paused = await caretaker_mod.pause_app(ctx, None)
    assert paused["generation"] == 2
    tick = await caretaker_mod.tick(ctx, 0)
    assert tick["paused"] is True
    assert all(item["result"] == "paused" for item in tick["admitted"])
    assert ctx.scheduled[-1][3] == timedelta(minutes=5)


@pytest.mark.anyio
async def test_caretaker_tick_coalesces_and_starts_latest_due_slot():
    ctx = FakeObjectContext()
    await caretaker_mod.start(ctx, None)
    await caretaker_mod.mark(ctx, "2026-12-23T10:00:00Z")
    await caretaker_mod.mark(ctx, "2026-12-23T10:10:00Z")
    tick = await caretaker_mod.tick(ctx, 0)
    results = {item["slot"]: item["result"] for item in tick["admitted"]}
    assert results["2026-12-23T10:10:00Z"] == "started"
    assert "2026-12-23T10:00:00Z" in ctx.state["schedule"]["coalesced_slots"]


@pytest.mark.anyio
async def test_caretaker_starts_work_again_the_day_after_the_cap_was_reached():
    ctx = FakeObjectContext()
    await caretaker_mod.start(ctx, None)

    async def tick_with(slot, number):
        await caretaker_mod.mark(ctx, slot)
        return (await caretaker_mod.tick(ctx, number))["admitted"][-1]["result"]

    results = [await tick_with(f"2026-12-23T10:0{n}:00Z", n) for n in range(4)]
    assert results == ["started", "started", "started", "task-cap"]
    ctx.now += timedelta(days=1)
    assert await tick_with("2026-12-24T10:00:00Z", 4) == "started"
    assert ctx.state["schedule"]["daily_tasks"] == 1
