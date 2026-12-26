"""What octo did in an app, step by step, with pictures of it.

Each repo keeps the story of its latest explore and of the latest repeat that found
something. A repeat where everything works keeps none. While the check runs it is kept in the
working file alone. When the check ends it is saved to Postgres, all at once, and read
back only when its owner opens the page on a machine that doesn't have it. So it never
wakes the database during a check, and a restart doesn't load every repo's pictures.
"""

from __future__ import annotations

import base64
import binascii
import logging

from agentteam_contracts import AppCheckActivity, AppCheckActivityUpload

from .durable import DurableError
from .store import Store

logger = logging.getLogger(__name__)

EVENTS_PER_CHECK = 800
EVENT_CHARS_PER_CHECK = 3_000_000
PICTURES_PER_CHECK = 80
PICTURE_BYTES = 150_000
PICTURE_BYTES_PER_CHECK = 5_000_000
_JPEG = b"\xff\xd8\xff"


class NotAPicture(ValueError):
    pass


class StoryFull(RuntimeError):
    pass


def _jpeg(encoded: str | None) -> bytes | None:
    if encoded is None:
        return None
    try:
        picture = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as error:
        raise NotAPicture("a picture must be base64") from error
    if not picture.startswith(_JPEG) or len(picture) > PICTURE_BYTES:
        raise NotAPicture("a picture must be a small JPEG")
    return picture


def add_events(store: Store, run_id: str, repo_id: int, items: list[AppCheckActivityUpload]) -> None:
    """Keep what is new. The same `seq` sent again changes nothing."""
    rows = []
    for item in items:
        picture = _jpeg(item.picture)
        shown = AppCheckActivity(**item.model_dump(exclude={"picture", "has_picture"}), has_picture=picture is not None)
        rows.append((run_id, repo_id, item.seq, shown.model_dump_json(), picture))
    with store.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.executemany("INSERT OR IGNORE INTO app_check_event VALUES (?, ?, ?, ?, ?)", rows)
        events, pictures, size, chars = connection.execute(
            "SELECT COUNT(*), COUNT(jpeg), COALESCE(SUM(LENGTH(jpeg)), 0), "
            "COALESCE(SUM(LENGTH(event_json)), 0) FROM app_check_event WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if (
            events > EVENTS_PER_CHECK or chars > EVENT_CHARS_PER_CHECK
            or pictures > PICTURES_PER_CHECK or size > PICTURE_BYTES_PER_CHECK
        ):
            raise StoryFull("this check has told enough")  # undoes this batch


def read_events(store: Store, run_id: str, after: int = 0) -> list[AppCheckActivity]:
    with store.connection() as connection:
        rows = connection.execute(
            "SELECT event_json FROM app_check_event WHERE run_id = ? AND seq > ? ORDER BY seq", (run_id, after)
        ).fetchall()
    return [AppCheckActivity.model_validate_json(row["event_json"]) for row in rows]


def read_picture(store: Store, run_id: str, seq: int) -> bytes | None:
    with store.connection() as connection:
        row = connection.execute(
            "SELECT jpeg FROM app_check_event WHERE run_id = ? AND seq = ?", (run_id, seq)
        ).fetchone()
    return row["jpeg"] if row else None


def forget_older(store: Store, run_id: str, repo_id: int) -> None:
    """Drop the stories of other checks of the same kind (the first letter of the run id)."""
    with store.connection() as connection:
        connection.execute(
            "DELETE FROM app_check_event WHERE repo_id = ? AND run_id <> ? AND substr(run_id, 1, 1) = ?",
            (repo_id, run_id, run_id[:1]),
        )


def forget_story(store: Store, run_id: str) -> None:
    with store.connection() as connection:
        connection.execute("DELETE FROM app_check_event WHERE run_id = ?", (run_id,))


def save_story(store: Store, run_id: str, repo_id: int) -> None:
    """Make the finished story outlive this machine. Without it the result still stands."""
    if store.durable is None:
        return
    with store.connection() as connection:
        rows = [dict(row) for row in connection.execute("SELECT * FROM app_check_event WHERE run_id = ?", (run_id,))]
    try:
        store.durable.save_story(repo_id, run_id, rows)
    except DurableError as error:
        logger.warning("story_not_saved error_type=%s", type(error).__name__)


def fetch_story(store: Store, run_id: str) -> None:
    """Bring a finished check's story to this machine, at most once."""
    if store.durable is None or run_id in store.stories_fetched:
        return
    with store.connection() as connection:
        here = connection.execute("SELECT 1 FROM app_check_event WHERE run_id = ? LIMIT 1", (run_id,)).fetchone()
    if here is None:
        try:
            rows = store.durable.load_story(run_id)
        except DurableError as error:
            # Asked again next time the page is opened.
            logger.warning("story_not_loaded error_type=%s", type(error).__name__)
            return
        with store.connection() as connection:
            connection.executemany(
                "INSERT OR IGNORE INTO app_check_event (run_id, repo_id, seq, event_json, jpeg) "
                "VALUES (:run_id, :repo_id, :seq, :event_json, :jpeg)",
                rows,
            )
    store.stories_fetched.add(run_id)
