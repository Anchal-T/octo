from agentteam_common.runtime_memory import (
    RuntimeLesson,
    close_at_commit,
    close_if_environment_changed,
    lesson_visible,
    reassert_after_revert,
)


def _lesson(**overrides) -> RuntimeLesson:
    payload = {
        "kind": "incident",
        "repo_id": 11,
        "app_id": "demo",
        "claim": "bookmark create failed",
        "valid_from_commit": "a" * 40,
        "source_digest": "s1",
        "manifest_digest": "m1",
        "fixture_digest": "f1",
        "flow_digest": "w1",
        "file_path": "bookmarks/views.py",
        "blob_hash": "b1",
    }
    payload.update(overrides)
    return RuntimeLesson(**payload)


def _visible(**overrides) -> dict:
    payload = {
        "repo_id": 11,
        "app_id": "demo",
        "commit": "c" * 40,
        "ancestors": {"a" * 40, "b" * 40},
        "source_digest": "s1",
        "manifest_digest": "m1",
        "fixture_digest": "f1",
        "flow_digest": "w1",
        "blob_hash": "b1",
    }
    payload.update(overrides)
    return payload


def test_lesson_is_hidden_from_other_app_and_non_ancestor():
    lesson = _lesson()
    visible = _visible()
    assert lesson_visible(lesson, **visible) is True
    assert lesson_visible(lesson, **{**visible, "app_id": "other"}) is False
    assert lesson_visible(lesson, **{**visible, "ancestors": {"z" * 40}}) is False


def test_environment_change_closes_lesson_without_a_git_commit():
    lesson = _lesson()
    closure = close_if_environment_changed(
        lesson,
        source_digest="s1",
        manifest_digest="m2",
        fixture_digest="f1",
        flow_digest="w1",
        blob_hash="b1",
        closing_id="env-2",
        recorded_commit="a" * 40,
        recorded_branch="feature",
    )
    assert closure is not None
    assert lesson.closed_by is None
    assert (
        lesson_visible(
            lesson,
            repo_id=11,
            app_id="demo",
            commit="a" * 40,
            ancestors=set(),
            source_digest="s1",
            manifest_digest="m2",
            fixture_digest="f1",
            flow_digest="w1",
            blob_hash="b1",
            closures=(closure,),
            branch="feature",
        )
        is False
    )


def test_unrelated_branch_still_sees_lesson_after_another_branch_digest_change():
    lesson = _lesson()
    closure = close_if_environment_changed(
        lesson,
        source_digest="s1",
        manifest_digest="m2",
        fixture_digest="f1",
        flow_digest="w1",
        blob_hash="b1",
        closing_id="env-2",
        recorded_commit="f" * 40,
        recorded_branch="feature",
    )
    assert closure is not None
    assert (
        lesson_visible(
            lesson,
            **_visible(
                commit="m" * 40,
                ancestors={"a" * 40},
                branch="main",
            ),
            closures=(closure,),
        )
        is True
    )


def test_descendant_of_closing_commit_does_not_see_lesson():
    lesson = _lesson()
    closure = close_at_commit(
        lesson, closing_commit="b" * 40, closing_id="fix-1", recorded_branch="main"
    )
    assert (
        lesson_visible(
            lesson,
            **_visible(commit="c" * 40, ancestors={"a" * 40, "b" * 40}, branch="main"),
            closures=(closure,),
        )
        is False
    )
    assert (
        lesson_visible(
            lesson,
            **_visible(commit="u" * 40, ancestors={"a" * 40}, branch="other"),
            closures=(closure,),
        )
        is True
    )


def test_revert_requires_executable_reassertion_not_ancestor_revival():
    lesson = _lesson()
    closure = close_at_commit(
        lesson, closing_commit="b" * 40, closing_id="fix-1", recorded_branch="main"
    )
    reverted = _visible(
        commit="d" * 40,
        ancestors={"a" * 40, "b" * 40, "c" * 40},
        branch="main",
    )
    assert lesson_visible(lesson, **reverted, closures=(closure,)) is False
    assert reassert_after_revert(lesson, new_commit="d" * 40, evidence_passed=False) is None
    revived = reassert_after_revert(lesson, new_commit="d" * 40, evidence_passed=True)
    assert revived is not None
    assert revived.valid_from_commit == "d" * 40
    assert revived.closed_by is None
    assert lesson_visible(revived, **reverted) is True
