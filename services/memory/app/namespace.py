from __future__ import annotations

import base64
import binascii
import json
import os
import re
from hashlib import sha256
from pathlib import Path

from agentteam_common import stable_id
from agentteam_common.atomic_write import (
    canonical_json_bytes,
    directory_lock,
    publish_bytes_atomically,
)
from agentteam_common.findings import (
    MAX_NEW_TASKS_PER_APP_PER_DAY,
    classify_signal,
    fingerprint_signal,
)
from agentteam_common.runtime_memory import (
    LessonClosure,
    RuntimeLesson,
    close_at_commit,
    close_if_environment_changed,
    lesson_visible,
)
from agentteam_contracts import (
    AppScope,
    FindingOccurrenceWrite,
    FindingUpsertResult,
    MaintenanceQueue,
    MaintenanceTask,
    ObservationBatch,
    RuntimeLessonClose,
    RuntimeLessonClosureRecord,
    RuntimeLessonQuery,
    RuntimeLessonQueryResult,
    RuntimeLessonRecord,
    RuntimeLessonWrite,
    ScopedRecord,
    StoredObservationBatch,
    TaskLaunchResult,
    TaskResolveResult,
)
from pydantic import ValidationError


class NamespaceError(ValueError):
    pass


class NamespaceMiss(NamespaceError):
    pass


class NamespaceConflict(NamespaceError):
    pass


class NamespaceUnreadable(NamespaceError):
    pass


UNREADABLE_MESSAGE = "stored observation is unreadable"
FINDING_UNREADABLE_MESSAGE = "stored finding is unreadable"
_ACTIVE_TASK_STATUSES = {"queued", "deferred", "running"}
_QUEUE_TASK_STATUSES = {"queued", "deferred", "running"}


def admit_new_app(scope: AppScope | None, action: str) -> AppScope:
    if scope is None:
        raise NamespaceError(f"missing app namespace before {action}")
    return scope


def index_cache_file(cache_root: Path, sha: str, scope: AppScope | None) -> Path:
    if re.fullmatch(r"[0-9a-f]{7,64}", sha) is None:
        raise NamespaceError("invalid commit sha")
    if scope is None:
        return cache_root / sha / "index.json"
    return cache_root / "apps" / str(scope.repo_id) / scope.app_id / sha / "index.json"


def _read_observation(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise NamespaceUnreadable(UNREADABLE_MESSAGE) from error


def _parse_observation(data: bytes) -> StoredObservationBatch:
    try:
        return StoredObservationBatch.model_validate_json(data)
    except ValidationError as error:
        raise NamespaceUnreadable(UNREADABLE_MESSAGE) from error


class NamespaceStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def write_record(self, scope: AppScope, key: str, claim: str, commit: str) -> str:
        admit_new_app(scope, "retrieval")
        record_id = stable_id("ev", f"{scope.repo_id}|{scope.app_id}|{key}")
        path = self._app_dir(scope) / "records" / f"{record_id}.json"
        payload: dict[str, object] = {
            "id": record_id,
            "claim": claim,
            "commit": commit,
            "key": key,
        }
        self._reject_conflict(path, payload)
        self._write_json(path, payload)
        return record_id

    def query(self, scope: AppScope, claim: str, commit: str) -> list[ScopedRecord]:
        admit_new_app(scope, "retrieval")
        return _matching(self._app_dir(scope) / "records", claim, commit)

    def write_proposal(
        self, scope: AppScope, key: str, op: str, claim: str, commit: str
    ) -> str:
        admit_new_app(scope, "proposals")
        proposal_id = stable_id("prop", f"{scope.repo_id}|{scope.app_id}|{key}")
        path = self._app_dir(scope) / "proposals" / f"{proposal_id}.json"
        payload: dict[str, object] = {
            "id": proposal_id,
            "op": op,
            "claim": claim,
            "commit": commit,
            "key": key,
        }
        self._reject_conflict(path, payload)
        self._write_json(path, payload)
        return proposal_id

    def write_artifact(self, scope: AppScope, content: bytes) -> str:
        admit_new_app(scope, "execution")
        digest = sha256(content).hexdigest()
        publish_bytes_atomically(self._app_dir(scope) / "artifacts" / digest, content)
        return digest

    def read_artifact(self, scope: AppScope, digest: str) -> bytes:
        admit_new_app(scope, "execution")
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise NamespaceError("invalid artifact digest")
        path = self._app_dir(scope) / "artifacts" / digest
        if not path.is_file():
            raise NamespaceMiss("artifact not found")
        return path.read_bytes()

    def write_observation(self, batch: ObservationBatch) -> str:
        # Identity excludes source/environment/timestamp/items, so a changed
        # safe payload for this collection is a conflict, never an overwrite.
        # The workflow layer collapses raw log text to line counts first, so
        # collected_at/items here are already the safe stored payload: a raw
        # text change with equal counts yields an identical batch and replays.
        scope = admit_new_app(batch.scope, "observations")
        observation_id = stable_id(
            "obs",
            f"{scope.repo_id}|{scope.app_id}|{batch.run_id}|"
            f"{batch.producer}|{batch.collection_id}",
        )
        payload: dict[str, object] = {
            "id": observation_id,
            **batch.model_dump(mode="json"),
        }
        expected = canonical_json_bytes(payload)
        folder = self._app_dir(scope) / "observations"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = folder / f"{observation_id}.json"
        with directory_lock(folder) as directory_fd:
            if path.is_file():
                # Identical bytes came from a validated batch; skip revalidation.
                current = _read_observation(path)
                if (
                    current != expected
                    and _parse_observation(current).model_dump(mode="json") != payload
                ):
                    raise NamespaceConflict(
                        "observation collection already exists with a different payload"
                    )
            else:
                publish_bytes_atomically(path, expected)
            os.fsync(directory_fd)
        return observation_id

    def read_observation(
        self, scope: AppScope, observation_id: str
    ) -> StoredObservationBatch:
        admit_new_app(scope, "observations")
        if re.fullmatch(r"obs-[0-9a-f]{64}", observation_id) is None:
            raise NamespaceError("invalid observation id")
        path = self._app_dir(scope) / "observations" / f"{observation_id}.json"
        if not path.is_file():
            raise NamespaceMiss("observation not found")
        stored = _parse_observation(_read_observation(path))
        if stored.id != observation_id or stored.scope != scope:
            raise NamespaceMiss("observation not found")
        return stored

    def upsert_finding(self, request: FindingOccurrenceWrite) -> FindingUpsertResult:
        scope = admit_new_app(request.scope, "findings")
        expected = fingerprint_signal(
            scope,
            request.signal,
            environment_digest=request.environment_digest,
            source_sha=request.source_sha,
        )
        if expected != request.fingerprint:
            raise NamespaceError("finding fingerprint mismatch")
        classification, eligible, _exclusion = classify_signal(request.signal)
        request = request.model_copy(
            update={
                "classification": classification,
                "admission_eligible": eligible,
            }
        )
        occurrence_id = stable_id(
            "occ",
            f"{scope.repo_id}|{scope.app_id}|{request.run_id}|"
            f"{request.producer}|{request.collection_id}|{request.signal.occurrence_key}",
        )
        finding_id = stable_id(
            "fnd", f"{scope.repo_id}|{scope.app_id}|{request.fingerprint}"
        )
        app_dir = self._app_dir(scope)
        app_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        occurrence_path = app_dir / "occurrences" / f"{occurrence_id}.json"
        finding_path = app_dir / "findings" / f"{finding_id}.json"
        request_payload = request.model_dump(mode="json")
        with directory_lock(app_dir) as directory_fd:
            if occurrence_path.is_file():
                stored = self._read_json(occurrence_path)
                stored_request = {
                    key: stored[key] for key in request_payload if key in stored
                }
                if stored_request != request_payload:
                    raise NamespaceConflict(
                        "finding occurrence already exists with a different payload"
                    )
                return FindingUpsertResult.model_validate(stored["result"])

            finding = (
                self._read_json(finding_path) if finding_path.is_file() else None
            )
            if finding is None:
                finding = {
                    "id": finding_id,
                    "scope": scope.model_dump(mode="json"),
                    "fingerprint": request.fingerprint,
                    "classification": request.classification,
                    "status": "open",
                    "first_seen": request.seen_at.isoformat(),
                    "last_seen": request.seen_at.isoformat(),
                    "occurrence_count": 0,
                    "occurrence_ids": [],
                    "active_task_id": None,
                    "last_task_id": None,
                    "attempt": 0,
                    "triage": request.triage.model_dump(mode="json"),
                }
            if occurrence_id in finding.get("occurrence_ids", []):
                result = FindingUpsertResult(
                    occurrence_id=occurrence_id,
                    finding_id=finding_id,
                    fingerprint=request.fingerprint,
                    task_id=finding.get("active_task_id")
                    if isinstance(finding.get("active_task_id"), str)
                    else None,
                    admission="updated" if finding.get("active_task_id") else "excluded",
                    occurrence_count=int(finding["occurrence_count"]),
                )
                occurrence_record = {
                    **request.model_dump(mode="json"),
                    "id": occurrence_id,
                    "result": result.model_dump(mode="json"),
                }
                self._write_json(occurrence_path, occurrence_record)
                os.fsync(directory_fd)
                return result
            finding["last_seen"] = request.seen_at.isoformat()
            finding["occurrence_count"] = int(finding["occurrence_count"]) + 1
            finding["occurrence_ids"] = [*finding.get("occurrence_ids", []), occurrence_id]
            finding["triage"] = request.triage.model_dump(mode="json")
            finding["classification"] = request.classification

            result = self._admit_finding_task(
                app_dir, scope, request, finding, finding_id
            )
            occurrence_record = {
                **request_payload,
                "id": occurrence_id,
                "result": result.model_dump(mode="json"),
            }
            self._write_json(finding_path, finding)
            self._write_json(occurrence_path, occurrence_record)
            os.fsync(directory_fd)
            return result

    def list_maintenance_queue(self, scope: AppScope) -> MaintenanceQueue:
        admit_new_app(scope, "tasks")
        folder = self._app_dir(scope) / "tasks"
        tasks: list[MaintenanceTask] = []
        if folder.is_dir():
            for path in sorted(folder.glob("tsk-*.json")):
                payload = self._read_json(path)
                if payload.get("status") in _QUEUE_TASK_STATUSES:
                    tasks.append(
                        MaintenanceTask.model_validate(
                            {
                                "task_id": payload["task_id"],
                                "finding_id": payload["finding_id"],
                                "fingerprint": payload["fingerprint"],
                                "status": payload["status"],
                                "attempt": payload["attempt"],
                                "occurrence_count": payload["occurrence_count"],
                                "deferred_reason": payload.get("deferred_reason"),
                                "regression_of": payload.get("regression_of"),
                                "triage": payload["triage"],
                                "issue_id": None,
                            }
                        )
                    )
        return MaintenanceQueue(tasks=tasks)

    def launch_task(self, scope: AppScope, task_id: str) -> TaskLaunchResult:
        admit_new_app(scope, "tasks")
        self._require_task_id(task_id)
        app_dir = self._app_dir(scope)
        path = app_dir / "tasks" / f"{task_id}.json"
        app_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory_lock(app_dir) as directory_fd:
            if not path.is_file():
                raise NamespaceMiss("task not found")
            task = self._read_json(path)
            if task.get("scope") != scope.model_dump(mode="json"):
                raise NamespaceMiss("task not found")
            if task.get("status") == "deferred":
                raise NamespaceConflict("deferred task cannot launch")
            if task.get("status") == "resolved":
                raise NamespaceConflict("resolved task cannot launch")
            if task.get("launch_id"):
                return TaskLaunchResult(
                    task_id=task_id,
                    launch_id=str(task["launch_id"]),
                    launch_count=int(task["launch_count"]),
                    status=task["status"],
                )
            launch_id = stable_id(
                "lnch", f"{scope.repo_id}|{scope.app_id}|{task_id}"
            )
            task["launch_id"] = launch_id
            task["launch_count"] = 1
            task["status"] = "running"
            self._write_json(path, task)
            os.fsync(directory_fd)
            return TaskLaunchResult(
                task_id=task_id,
                launch_id=launch_id,
                launch_count=1,
                status="running",
            )

    def resolve_task(self, scope: AppScope, task_id: str) -> TaskResolveResult:
        admit_new_app(scope, "tasks")
        self._require_task_id(task_id)
        app_dir = self._app_dir(scope)
        path = app_dir / "tasks" / f"{task_id}.json"
        app_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory_lock(app_dir) as directory_fd:
            if not path.is_file():
                raise NamespaceMiss("task not found")
            task = self._read_json(path)
            if task.get("scope") != scope.model_dump(mode="json"):
                raise NamespaceMiss("task not found")
            finding_id = str(task["finding_id"])
            finding_path = app_dir / "findings" / f"{finding_id}.json"
            task["status"] = "resolved"
            self._write_json(path, task)
            if finding_path.is_file():
                finding = self._read_json(finding_path)
                finding["status"] = "resolved"
                if finding.get("active_task_id") == task_id:
                    finding["active_task_id"] = None
                self._write_json(finding_path, finding)
            os.fsync(directory_fd)
            return TaskResolveResult(task_id=task_id, finding_id=finding_id)

    def write_lesson(self, request: RuntimeLessonWrite) -> RuntimeLessonRecord:
        if not request.evidence_passed:
            raise NamespaceError("runtime lesson requires executable evidence")
        scope = admit_new_app(request.scope, "lessons")
        lesson_id = stable_id(
            "les",
            f"{scope.repo_id}|{scope.app_id}|{request.kind}|{request.claim}|"
            f"{request.valid_from_commit}|{request.blob_hash}|{request.flow_digest}",
        )
        record = RuntimeLessonRecord(
            **request.model_dump(),
            id=lesson_id,
            closed_by=None,
        )
        app_dir = self._app_dir(scope)
        path = app_dir / "lessons" / f"{lesson_id}.json"
        app_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory_lock(app_dir) as directory_fd:
            if path.is_file():
                stored = RuntimeLessonRecord.model_validate(self._read_json(path))
                if stored.model_dump(mode="json") != record.model_dump(mode="json"):
                    raise NamespaceConflict(
                        "runtime lesson already exists with a different payload"
                    )
                return stored
            self._write_json(path, record.model_dump(mode="json"))
            os.fsync(directory_fd)
        return record

    def query_lessons(self, request: RuntimeLessonQuery) -> RuntimeLessonQueryResult:
        scope = admit_new_app(request.scope, "lessons")
        folder = self._app_dir(scope) / "lessons"
        if not folder.is_dir():
            return RuntimeLessonQueryResult(lessons=[])
        visible: list[RuntimeLessonRecord] = []
        ancestors = set(request.ancestors)
        for path in sorted(folder.glob("*.json")):
            record = RuntimeLessonRecord.model_validate(self._read_json(path))
            lesson = RuntimeLesson(
                kind=record.kind,
                repo_id=scope.repo_id,
                app_id=scope.app_id,
                claim=record.claim,
                valid_from_commit=record.valid_from_commit,
                source_digest=record.source_digest,
                manifest_digest=record.manifest_digest,
                fixture_digest=record.fixture_digest,
                flow_digest=record.flow_digest,
                file_path=record.file_path,
                blob_hash=record.blob_hash,
                closed_by=record.closed_by,
            )
            if lesson_visible(
                lesson,
                repo_id=scope.repo_id,
                app_id=scope.app_id,
                commit=request.commit,
                ancestors=ancestors,
                source_digest=request.source_digest,
                manifest_digest=request.manifest_digest,
                fixture_digest=request.fixture_digest,
                flow_digest=request.flow_digest,
                blob_hash=request.blob_hash,
                closures=self._lesson_closures(scope, record.id),
                branch=request.branch,
            ):
                visible.append(record)
        return RuntimeLessonQueryResult(lessons=visible)

    def close_lesson(self, request: RuntimeLessonClose) -> RuntimeLessonClosureRecord:
        scope = admit_new_app(request.scope, "lessons")
        path = self._app_dir(scope) / "lessons" / f"{request.lesson_id}.json"
        if not path.is_file():
            raise NamespaceMiss("lesson not found")
        record = RuntimeLessonRecord.model_validate(self._read_json(path))
        lesson = RuntimeLesson(
            kind=record.kind,
            repo_id=scope.repo_id,
            app_id=scope.app_id,
            claim=record.claim,
            valid_from_commit=record.valid_from_commit,
            source_digest=record.source_digest,
            manifest_digest=record.manifest_digest,
            fixture_digest=record.fixture_digest,
            flow_digest=record.flow_digest,
            file_path=record.file_path,
            blob_hash=record.blob_hash,
            closed_by=record.closed_by,
        )
        if request.kind == "commit":
            closure = close_at_commit(
                lesson,
                closing_commit=request.commit,
                closing_id=request.closing_id,
                recorded_branch=request.branch,
            )
        else:
            if None in (
                request.source_digest,
                request.manifest_digest,
                request.fixture_digest,
                request.flow_digest,
                request.blob_hash,
            ):
                raise NamespaceError("environment closure requires the closing digests")
            closure = close_if_environment_changed(
                lesson,
                source_digest=request.source_digest or "",
                manifest_digest=request.manifest_digest or "",
                fixture_digest=request.fixture_digest or "",
                flow_digest=request.flow_digest or "",
                blob_hash=request.blob_hash or "",
                closing_id=request.closing_id,
                recorded_commit=request.commit,
                recorded_branch=request.branch,
            )
            if closure is None:
                raise NamespaceError("environment digests did not change")
        closure_id = stable_id(
            "lcl",
            f"{request.lesson_id}|{closure.kind}|{closure.closing_id}|"
            f"{closure.closing_commit}|{closure.recorded_commit}|"
            f"{closure.recorded_branch}|{closure.source_digest}|"
            f"{closure.manifest_digest}|{closure.fixture_digest}|"
            f"{closure.flow_digest}|{closure.blob_hash}",
        )
        stored = RuntimeLessonClosureRecord(
            **request.model_dump(),
            id=closure_id,
        )
        folder = self._closure_dir(scope, request.lesson_id)
        closure_path = folder / f"{closure_id}.json"
        app_dir = self._app_dir(scope)
        app_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with directory_lock(app_dir) as directory_fd:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            if closure_path.is_file():
                existing = RuntimeLessonClosureRecord.model_validate(
                    self._read_json(closure_path)
                )
                if existing.model_dump(mode="json") != stored.model_dump(mode="json"):
                    raise NamespaceConflict(
                        "runtime lesson closure already exists with a different payload"
                    )
                return existing
            self._write_json(closure_path, stored.model_dump(mode="json"))
            os.fsync(directory_fd)
        return stored

    def _closure_dir(self, scope: AppScope, lesson_id: str) -> Path:
        return self._app_dir(scope) / "lesson-closures" / lesson_id

    def _lesson_closures(self, scope: AppScope, lesson_id: str) -> list[LessonClosure]:
        folder = self._closure_dir(scope, lesson_id)
        if not folder.is_dir():
            return []
        closures: list[LessonClosure] = []
        for path in sorted(folder.glob("*.json")):
            record = RuntimeLessonClosureRecord.model_validate(self._read_json(path))
            closures.append(
                LessonClosure(
                    kind=record.kind,
                    closing_id=record.closing_id,
                    closing_commit=record.commit if record.kind == "commit" else None,
                    recorded_commit=record.commit,
                    recorded_branch=record.branch,
                    source_digest=record.source_digest,
                    manifest_digest=record.manifest_digest,
                    fixture_digest=record.fixture_digest,
                    flow_digest=record.flow_digest,
                    blob_hash=record.blob_hash,
                )
            )
        return closures

    def _admit_finding_task(
        self,
        app_dir: Path,
        scope: AppScope,
        request: FindingOccurrenceWrite,
        finding: dict[str, object],
        finding_id: str,
    ) -> FindingUpsertResult:
        occurrence_count = int(finding["occurrence_count"])
        if not request.admission_eligible:
            finding["status"] = "open"
            return FindingUpsertResult(
                occurrence_id=stable_id(
                    "occ",
                    f"{scope.repo_id}|{scope.app_id}|{request.run_id}|"
                    f"{request.producer}|{request.collection_id}|"
                    f"{request.signal.occurrence_key}",
                ),
                finding_id=finding_id,
                fingerprint=request.fingerprint,
                task_id=None,
                admission="excluded",
                reason=request.classification,
                occurrence_count=occurrence_count,
            )

        active_task_id = finding.get("active_task_id")
        if isinstance(active_task_id, str) and active_task_id:
            task_path = app_dir / "tasks" / f"{active_task_id}.json"
            task = self._read_json(task_path)
            if task.get("status") in _ACTIVE_TASK_STATUSES:
                task["occurrence_count"] = int(task["occurrence_count"]) + 1
                task["last_seen"] = request.seen_at.isoformat()
                self._write_json(task_path, task)
                finding["status"] = "open"
                return FindingUpsertResult(
                    occurrence_id=stable_id(
                        "occ",
                        f"{scope.repo_id}|{scope.app_id}|{request.run_id}|"
                        f"{request.producer}|{request.collection_id}|"
                        f"{request.signal.occurrence_key}",
                    ),
                    finding_id=finding_id,
                    fingerprint=request.fingerprint,
                    task_id=active_task_id,
                    admission="updated",
                    occurrence_count=occurrence_count,
                    regression_of=task.get("regression_of"),
                )

        previous_task_id = finding.get("last_task_id")
        resolved_regression = (
            finding.get("status") == "resolved"
            and isinstance(previous_task_id, str)
            and previous_task_id
        )
        attempt = int(finding.get("attempt") or 0) + 1
        task_id = stable_id(
            "tsk",
            f"{scope.repo_id}|{scope.app_id}|{request.fingerprint}|{attempt}",
        )
        day = request.seen_at.date().isoformat()
        cap_path = app_dir / "admissions" / f"{day}.json"
        queued_today = 0
        if cap_path.is_file():
            queued_today = int(self._read_json(cap_path).get("queued_new_tasks", 0))
        deferred = queued_today >= MAX_NEW_TASKS_PER_APP_PER_DAY
        status = "deferred" if deferred else "queued"
        admission = (
            "regression"
            if resolved_regression and not deferred
            else ("deferred" if deferred else "queued")
        )
        reason = "daily_task_cap" if deferred else None
        regression_of = previous_task_id if resolved_regression else None
        task = {
            "task_id": task_id,
            "finding_id": finding_id,
            "fingerprint": request.fingerprint,
            "scope": scope.model_dump(mode="json"),
            "status": status,
            "attempt": attempt,
            "occurrence_count": 1,
            "deferred_reason": reason,
            "regression_of": regression_of,
            "triage": request.triage.model_dump(mode="json"),
            "issue_id": None,
            "first_seen": request.seen_at.isoformat(),
            "last_seen": request.seen_at.isoformat(),
            "launch_id": None,
            "launch_count": 0,
        }
        self._write_json(app_dir / "tasks" / f"{task_id}.json", task)
        if not deferred:
            cap_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self._write_json(cap_path, {"queued_new_tasks": queued_today + 1})
        finding["status"] = "open"
        finding["active_task_id"] = task_id
        finding["last_task_id"] = task_id
        finding["attempt"] = attempt
        return FindingUpsertResult(
            occurrence_id=stable_id(
                "occ",
                f"{scope.repo_id}|{scope.app_id}|{request.run_id}|"
                f"{request.producer}|{request.collection_id}|"
                f"{request.signal.occurrence_key}",
            ),
            finding_id=finding_id,
            fingerprint=request.fingerprint,
            task_id=task_id,
            admission=admission,
            reason=reason,
            regression_of=regression_of,
            occurrence_count=occurrence_count,
        )

    def _read_json(self, path: Path) -> dict[str, object]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise NamespaceUnreadable(FINDING_UNREADABLE_MESSAGE) from error
        if not isinstance(payload, dict):
            raise NamespaceUnreadable(FINDING_UNREADABLE_MESSAGE)
        return payload

    @staticmethod
    def _require_task_id(task_id: str) -> None:
        if re.fullmatch(r"tsk-[0-9a-f]{64}", task_id) is None:
            raise NamespaceError("invalid task id")

    def _reject_conflict(self, path: Path, payload: dict[str, object]) -> None:
        if not path.is_file():
            return
        current = json.loads(path.read_text(encoding="utf-8"))
        if any(
            current.get(field) != value
            for field, value in payload.items()
            if field != "id"
        ):
            raise NamespaceConflict("idempotency key reused with a different record")

    def _app_dir(self, scope: AppScope) -> Path:
        return self.root / "apps" / str(scope.repo_id) / scope.app_id

    @staticmethod
    def _write_json(path: Path, payload: dict[str, object]) -> None:
        publish_bytes_atomically(path, canonical_json_bytes(payload))


def decode_artifact(content_base64: str) -> bytes:
    try:
        content = base64.b64decode(content_base64, validate=True)
    except binascii.Error as error:
        raise NamespaceError("invalid artifact contents") from error
    if len(content) > 1_000_000:
        raise NamespaceError("artifact is too large")
    return content


def _matching(folder: Path, claim: str, commit: str) -> list[ScopedRecord]:
    if not folder.is_dir():
        return []
    records: list[ScopedRecord] = []
    for path in sorted(folder.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("claim") == claim and payload.get("commit") == commit:
            records.append(
                ScopedRecord(
                    id=str(payload["id"]),
                    claim=claim,
                    commit=commit,
                )
            )
    return records
