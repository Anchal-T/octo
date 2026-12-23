from agentteam_common.runtime_memory import (
    RuntimeLesson,
    close_if_environment_changed,
    lesson_visible,
    reassert_after_revert,
)


def _lesson(**overrides) -> RuntimeLesson:
    payload = dict(
        kind="incident",
        repo_id=11,
        app_id="demo",
        claim="bookmark create failed",
        valid_from_commit="a" * 40,
        source_digest="s1",
        manifest_digest="m1",
        fixture_digest="f1",
        flow_digest="w1",
        file_path="bookmarks/views.py",
        blob_hash="b1",
    )
    payload.update(overrides)
    return RuntimeLesson(**payload)


def test_lesson_is_hidden_from_other_app_and_non_ancestor():
    lesson = _lesson()
    visible = dict(
        repo_id=11,
        app_id="demo",
        commit="c" * 40,
        ancestors={"a" * 40, "b" * 40},
        source_digest="s1",
        manifest_digest="m1",
        fixture_digest="f1",
        flow_digest="w1",
        blob_hash="b1",
    )
    assert lesson_visible(lesson, **visible) is True
    assert lesson_visible(lesson, **{**visible, "app_id": "other"}) is False
    assert lesson_visible(lesson, **{**visible, "ancestors": {"z" * 40}}) is False


def test_environment_change_closes_lesson_without_a_git_commit():
    lesson = _lesson()
    closed = close_if_environment_changed(
        lesson,
        source_digest="s1",
        manifest_digest="m2",
        fixture_digest="f1",
        flow_digest="w1",
        blob_hash="b1",
        closing_id="env-2",
    )
    assert closed.closed_by == "env-2"
    assert (
        lesson_visible(
            closed,
            repo_id=11,
            app_id="demo",
            commit="a" * 40,
            ancestors=set(),
            source_digest="s1",
            manifest_digest="m2",
            fixture_digest="f1",
            flow_digest="w1",
            blob_hash="b1",
        )
        is False
    )


def test_revert_requires_executable_reassertion_not_ancestor_revival():
    closed = _lesson(closed_by="fix-1")
    assert (
        lesson_visible(
            closed,
            repo_id=11,
            app_id="demo",
            commit="a" * 40,
            ancestors=set(),
            source_digest="s1",
            manifest_digest="m1",
            fixture_digest="f1",
            flow_digest="w1",
            blob_hash="b1",
        )
        is False
    )
    assert reassert_after_revert(closed, new_commit="d" * 40, evidence_passed=False) is None
    revived = reassert_after_revert(closed, new_commit="d" * 40, evidence_passed=True)
    assert revived is not None
    assert revived.valid_from_commit == "d" * 40
    assert revived.closed_by is None
