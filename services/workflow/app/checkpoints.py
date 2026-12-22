import fcntl
import json
import os
import re
import tempfile
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path
from typing import Any


class CheckpointError(RuntimeError):
    pass


def _encode(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


class SandboxCheckpoints:
    def __init__(self, root: str | Path, workflow_id: str) -> None:
        self.directory = Path(root) / _digest(workflow_id.encode())

    def restore(self, checkpoint: str, base_commit: str) -> str:
        if not re.fullmatch(r"[0-9a-f]{64}", checkpoint):
            raise CheckpointError("Invalid sandbox checkpoint digest")
        path = self.directory / f"snapshot-{checkpoint}.json"
        try:
            data = path.read_bytes()
            if _digest(data) != checkpoint:
                raise CheckpointError("Sandbox checkpoint failed its integrity check")
            content = json.loads(data)
            if content["base_commit"] != base_commit or not isinstance(
                content["patch"], str
            ):
                raise CheckpointError(
                    "Sandbox checkpoint does not match the requested base"
                )
            return content["patch"]
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CheckpointError("Sandbox checkpoint is missing or invalid") from error

    def run_action(
        self,
        step: str,
        *,
        base_commit: str,
        inputs: dict[str, Any],
        run: Callable[[], tuple[dict[str, Any], str]],
    ) -> dict[str, Any]:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        stem = f"action-{_digest(step.encode())}"
        receipt_path = self.directory / f"{stem}.json"
        input_digest = _digest(_encode(inputs))
        with (self.directory / f"{stem}.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if receipt_path.exists():
                receipt = self._read_receipt(receipt_path)
                if receipt["input_digest"] != input_digest:
                    raise CheckpointError(
                        "Sandbox action was retried with different inputs"
                    )
                self.restore(receipt["result"]["checkpoint"], base_commit)
                return receipt["result"]

            result, patch = run()
            snapshot = _encode({"base_commit": base_commit, "patch": patch})
            checkpoint = _digest(snapshot)
            snapshot_path = self.directory / f"snapshot-{checkpoint}.json"
            if snapshot_path.exists():
                self.restore(checkpoint, base_commit)
            else:
                self._publish(snapshot_path, snapshot)
            result = {**result, "checkpoint": checkpoint}
            receipt = {"step": step, "input_digest": input_digest, "result": result}
            self._publish(
                receipt_path,
                _encode({"digest": _digest(_encode(receipt)), "data": receipt}),
            )
            return result

    def history(self) -> list[dict[str, str]]:
        receipts = [
            self._read_receipt(path) for path in self.directory.glob("action-*.json")
        ]
        return [
            {"step": receipt["step"], "checkpoint": receipt["result"]["checkpoint"]}
            for receipt in sorted(receipts, key=lambda item: item["step"])
        ]

    @staticmethod
    def _read_receipt(path: Path) -> dict[str, Any]:
        try:
            envelope = json.loads(path.read_bytes())
            receipt = envelope["data"]
            if envelope["digest"] != _digest(_encode(receipt)):
                raise CheckpointError(
                    "Sandbox action receipt failed its integrity check"
                )
            return receipt
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise CheckpointError(
                "Sandbox action receipt is missing or invalid"
            ) from error

    @staticmethod
    def _publish(path: Path, data: bytes) -> None:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            pending = Path(temporary.name)
            try:
                temporary.write(data)
                temporary.flush()
                os.fsync(temporary.fileno())
                os.replace(pending, path)
                directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                pending.unlink(missing_ok=True)
