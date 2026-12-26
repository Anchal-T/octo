from agentteam_common.scheduler import AppSchedule, admit_slot, mark_due, pause, resume


def test_missed_slots_coalesce_and_duplicate_start_is_rejected():
    schedule = AppSchedule(app_id="demo")
    mark_due(schedule, "2026-12-23T10:00:00Z")
    mark_due(schedule, "2026-12-23T10:05:00Z")
    mark_due(schedule, "2026-12-23T10:10:00Z")
    assert admit_slot(schedule, "2026-12-23T10:10:00Z", generation=1) == "started"
    assert schedule.coalesced_slots == [
        "2026-12-23T10:00:00Z",
        "2026-12-23T10:05:00Z",
    ]
    assert admit_slot(schedule, "2026-12-23T10:10:00Z", generation=1) == "duplicate"


def test_pause_fences_generation_and_caps_defer_work():
    schedule = AppSchedule(app_id="demo")
    pause(schedule)
    assert admit_slot(schedule, "2026-12-23T11:00:00Z", generation=1) == "paused"
    resume(schedule)
    assert admit_slot(schedule, "2026-12-23T11:00:00Z", generation=1) == "stale-generation"
    schedule.daily_tasks = 3
    assert admit_slot(schedule, "2026-12-23T11:05:00Z", generation=2) == "task-cap"
    schedule.daily_tasks = 0
    schedule.open_prs = 1
    assert admit_slot(schedule, "2026-12-23T11:10:00Z", generation=2) == "pr-cap"


def test_started_slots_increment_the_daily_cap_and_reject_coalesced_replays():
    schedule = AppSchedule(app_id="demo")
    for slot in (
        "2026-12-23T10:00:00Z",
        "2026-12-23T10:05:00Z",
        "2026-12-23T10:10:00Z",
        "2026-12-23T10:15:00Z",
    ):
        mark_due(schedule, slot)
        result = admit_slot(schedule, slot, generation=1)
        if schedule.daily_tasks < 3 and result == "started":
            continue
    assert schedule.daily_tasks == 3
    assert admit_slot(schedule, "2026-12-23T10:20:00Z", generation=1) == "task-cap"
    coalesced = AppSchedule(app_id="demo")
    mark_due(coalesced, "2026-12-23T10:00:00Z")
    mark_due(coalesced, "2026-12-23T10:10:00Z")
    assert admit_slot(coalesced, "2026-12-23T10:10:00Z", generation=1) == "started"
    assert admit_slot(coalesced, "2026-12-23T10:00:00Z", generation=1) == "duplicate"
