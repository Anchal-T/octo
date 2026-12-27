from __future__ import annotations

import json
from pathlib import Path

from .atomic_write import canonical_json_bytes, publish_bytes_atomically

_ACTIVE = frozenset({"starting", "running", "stopping", "cleanup_failed"})


class RuntimeStateError(ValueError):
    pass


def receipt_path(state_dir: Path, app_id: str, run_id: str) -> Path:
    return state_dir / app_id / f"{run_id}.json"


def write_receipt(state_dir: Path, receipt: dict[str, object]) -> Path:
    app_id = str(receipt["app_id"])
    run_id = str(receipt["run_id"])
    path = receipt_path(state_dir, app_id, run_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    publish_bytes_atomically(path, canonical_json_bytes(receipt))
    return path


def load_receipts(state_dir: Path, app_id: str) -> list[dict[str, object]]:
    folder = state_dir / app_id
    if not folder.is_dir():
        return []
    receipts: list[dict[str, object]] = []
    for path in sorted(folder.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise RuntimeStateError("runtime receipt is unreadable") from error
        if not isinstance(payload, dict):
            raise RuntimeStateError("runtime receipt is unreadable")
        receipts.append(payload)
    return receipts


def unfinished_receipts(state_dir: Path, app_id: str) -> list[dict[str, object]]:
    return [
        receipt
        for receipt in load_receipts(state_dir, app_id)
        if receipt.get("status") in _ACTIVE
        and receipt.get("app_id") == app_id
        and isinstance(receipt.get("run_id"), str)
    ]
