"""Measure memory per container (Docker) or per process group (/proc).

Standard library only, so it runs on any host that can run the stack.

    python -m deploy.measure.measure docker --project deploy --label before \
        --out /tmp/before.json
    python -m deploy.measure.measure proc --group xtdb='java.*xtdb' \
        --group restate=restate-server --label local --out /tmp/local.json
    python -m deploy.measure.measure compare /tmp/before.json /tmp/after.json

A run has an idle phase. With --load-cmd it adds a load phase, sampled while the
command runs, and an after phase. Memory is the OS working set as `docker stats`
reports it, or the summed VmRSS of the matching processes. "peak" is the
high-water mark the OS keeps (cgroup memory.peak, or VmHWM): it counts from the
process start and includes the startup spike.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

MIB = 1024 * 1024
TOTAL = "TOTAL"
_DASH = "—"
_MINUS = "−"

_UNITS = {
    "b": 1,
    "kb": 1000,
    "mb": 1000**2,
    "gb": 1000**3,
    "tb": 1000**4,
    "kib": 1024,
    "mib": 1024**2,
    "gib": 1024**3,
    "tib": 1024**4,
}
_SIZE = re.compile(r"^\s*(\d*\.?\d+)\s*([A-Za-z]+)\s*$")


@dataclass(frozen=True)
class Reading:
    used: int
    peak: int | None = None


Sample = dict[str, Reading]


@dataclass
class Settings:
    interval: float = 5.0
    settle: float = 60.0
    idle: float = 120.0
    post_settle: float = 30.0
    load_cmd: str | None = None
    load_timeout: float = 1800.0
    label: str = ""


def parse_size(text: str) -> int:
    """Parse '540.3MiB', '12.5kB', '1GB' into bytes. A unit is required."""
    match = _SIZE.match(text)
    if match is None:
        raise ValueError(f"not a size: {text!r}")
    unit = _UNITS.get(match.group(2).lower())
    if unit is None:
        raise ValueError(f"unknown size unit in {text!r}")
    return int(float(match.group(1)) * unit)


def parse_docker_stats(output: str) -> dict[str, int]:
    """Map container name to bytes in use from `docker stats --format {{json .}}`."""
    result: dict[str, int] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            result[row["Name"]] = parse_size(row["MemUsage"].split("/")[0])
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise ValueError(f"unexpected docker stats line: {line[:120]!r}") from error
    return result


def parse_docker_ps(output: str) -> dict[str, dict]:
    """Map container name to id, image, compose service, compose project and labels."""
    result: dict[str, dict] = {}
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            name = row["Names"]
            labels = dict(
                item.split("=", 1)
                for item in row.get("Labels", "").split(",")
                if "=" in item
            )
            result[name] = {
                "id": row["ID"],
                "image": row["Image"],
                "service": labels.get("com.docker.compose.service", name),
                "project": labels.get("com.docker.compose.project", ""),
                "labels": labels,
            }
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"unexpected docker ps line: {line[:120]!r}") from error
    return result


def parse_memory_stat(text: str) -> dict[str, int]:
    """Parse cgroup v2 `memory.stat` (`key value` per line); skip anything else."""
    stat: dict[str, int] = {}
    for line in text.splitlines():
        key, _, value = line.partition(" ")
        if key and value.strip().isdigit():
            stat[key] = int(value)
    return stat


# What each --memory-kind counts. docker stats = cgroup usage minus inactive page cache.
MEMORY_KINDS = ("docker_stats", "anon", "current")


def read_cgroup_peak(
    container_id: str, root: Path = Path("/sys/fs/cgroup")
) -> int | None:
    """Return cgroup v2 memory.peak for a container, or None when unavailable."""
    candidates = [
        root / "system.slice" / f"docker-{container_id}.scope" / "memory.peak",
        root / "docker" / container_id / "memory.peak",
    ]
    try:
        candidates.extend(root.glob(f"**/docker-{container_id}.scope/memory.peak"))
        for path in candidates:
            if path.is_file():
                return int(path.read_text().strip())
    except (OSError, ValueError):
        return None
    return None


def _run_docker(argv: Sequence[str]) -> str:
    result = subprocess.run(
        argv, capture_output=True, text=True, timeout=120, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{' '.join(argv[:2])} failed: {result.stderr.strip()[:300]}"
        )
    return result.stdout


class DockerSampler:
    source = "docker"

    def __init__(
        self,
        project: str | None = None,
        only: Sequence[str] = (),
        also_labels: Sequence[str] = (),
        memory_kind: str = "docker_stats",
        runner: Callable[[Sequence[str]], str] = _run_docker,
        cgroup_root: Path = Path("/sys/fs/cgroup"),
    ) -> None:
        if memory_kind not in MEMORY_KINDS:
            raise ValueError(f"memory_kind must be one of {', '.join(MEMORY_KINDS)}")
        self.memory_kind = memory_kind
        self.project = project
        self.only = tuple(only)
        self.also_labels = tuple(also_labels)
        self.runner = runner
        self.cgroup_root = cgroup_root
        self.images: dict[str, str] = {}
        self._seen: set[str] = set()

    def _used(self, container: str, docker_stats_bytes: int) -> int:
        """`docker stats` moves with how the kernel classifies page cache, so the
        stable choices read the container's own cgroup instead."""
        if self.memory_kind == "docker_stats":
            return docker_stats_bytes
        try:
            stat = parse_memory_stat(
                self.runner(
                    ["docker", "exec", container, "cat", "/sys/fs/cgroup/memory.stat"]
                )
            )
        except RuntimeError as error:
            raise RuntimeError(
                f"cannot read memory.stat of {container}: {error}"
            ) from error
        if "anon" not in stat:
            raise RuntimeError(f"memory.stat of {container} has no 'anon' line")
        if self.memory_kind == "anon":
            return stat["anon"]
        return sum(stat.get(key, 0) for key in ("anon", "file", "kernel_stack", "slab"))

    def sample(self) -> Sample:
        usage = parse_docker_stats(
            self.runner(["docker", "stats", "--no-stream", "--format", "{{json .}}"])
        )
        info = parse_docker_ps(
            self.runner(["docker", "ps", "--no-trunc", "--format", "{{json .}}"])
        )
        result: Sample = {}
        grouped: dict[str, list[Reading]] = {}
        for name, used in usage.items():
            meta = info.get(name)
            if meta is None:  # stopped between the two calls
                continue
            reading = Reading(
                self._used(name, used), read_cgroup_peak(meta["id"], self.cgroup_root)
            )
            extra = next(
                (
                    label
                    for label in self.also_labels
                    if meta["labels"].get(label.partition("=")[0])
                    == label.partition("=")[2]
                ),
                None,
            )
            if extra is not None:
                # Containers started outside compose, such as sandboxes, are summed
                # into one row named after the label, e.g. agentteam.sandbox -> sandbox.
                grouped.setdefault(
                    extra.partition("=")[0].rsplit(".", 1)[-1], []
                ).append(reading)
                continue
            if self.project and meta["project"] != self.project:
                continue
            if self.only and meta["service"] not in self.only:
                continue
            key = meta["service"] if meta["service"] not in result else name
            result[key] = reading
            self.images[key] = meta["image"]
            self._seen.add(meta["service"])
        for key, readings in grouped.items():
            peaks = [r.peak for r in readings]
            result[key] = Reading(
                sum(r.used for r in readings),
                sum(peaks) if all(p is not None for p in peaks) else None,
            )
        return result

    def unmatched(self) -> list[str]:
        return [name for name in self.only if name not in self._seen]

    def multiple(self) -> dict[str, int]:
        return {}


class ProcSampler:
    source = "proc"

    def __init__(
        self,
        patterns: Mapping[str, str],
        proc_root: Path = Path("/proc"),
        self_pid: int | None = None,
    ) -> None:
        self.patterns = {
            name: re.compile(pattern) for name, pattern in patterns.items()
        }
        self.proc_root = proc_root
        self.self_pid = os.getpid() if self_pid is None else self_pid
        self.images: dict[str, str] = {}
        self._seen: set[str] = set()
        self._roots: dict[str, int] = {}

    def _ppid(self, pid: int) -> int | None:
        try:
            text = (self.proc_root / str(pid) / "stat").read_text()
            return int(text[text.rindex(")") + 1 :].split()[1])
        except (OSError, ValueError, IndexError):
            return None

    def _excluded(self) -> set[int]:
        """This process and its ancestors: their command lines contain the patterns."""
        excluded: set[int] = set()
        pid: int | None = self.self_pid
        while pid is not None and pid > 1 and pid not in excluded:
            excluded.add(pid)
            pid = self._ppid(pid)
        return excluded

    @staticmethod
    def _kb(status: str, field_name: str) -> int | None:
        match = re.search(rf"^{field_name}:\s+(\d+)\s*kB", status, re.MULTILINE)
        return int(match.group(1)) * 1024 if match else None

    def sample(self) -> Sample:
        excluded = self._excluded()
        totals: dict[str, list[int]] = {}
        matched: dict[str, list[int]] = {}
        for entry in self.proc_root.iterdir():
            if not entry.name.isdigit() or int(entry.name) in excluded:
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
                if not raw:
                    continue
                cmdline = raw.replace(b"\0", b" ").decode("utf-8", "replace")
                name = next(
                    (n for n, rx in self.patterns.items() if rx.search(cmdline)), None
                )
                if name is None:
                    continue
                status = (entry / "status").read_text()
            except OSError:  # the process exited while we were scanning
                continue
            used = self._kb(status, "VmRSS")
            if used is None:
                continue
            peak = self._kb(status, "VmHWM")
            bucket = totals.setdefault(name, [0, 0])
            bucket[0] += used
            bucket[1] += peak if peak is not None else used
            matched.setdefault(name, []).append(int(entry.name))
        for name, pids in matched.items():
            # A process whose parent also matched is a worker of that process.
            roots = sum(self._ppid(pid) not in pids for pid in pids)
            self._roots[name] = max(self._roots.get(name, 0), roots)
        self._seen.update(totals)
        return {name: Reading(used, peak) for name, (used, peak) in totals.items()}

    def multiple(self) -> dict[str, int]:
        """Groups that matched more than one unrelated process: their memory is summed."""
        return {name: count for name, count in self._roots.items() if count > 1}

    def unmatched(self) -> list[str]:
        return [name for name in self.patterns if name not in self._seen]


def summarise(samples: Sequence[Mapping[str, Reading]]) -> dict[str, dict]:
    """Per-name and TOTAL statistics. TOTAL is summed within each sample, then reduced."""
    per_name: dict[str, list[Reading]] = {}
    totals: list[int] = []
    total_peaks: list[int] = []
    any_peak = False
    for sample in samples:
        for name, reading in sample.items():
            per_name.setdefault(name, []).append(reading)
        totals.append(sum(r.used for r in sample.values()))
        total_peaks.append(
            sum(r.peak if r.peak is not None else r.used for r in sample.values())
        )
        any_peak = any_peak or any(r.peak is not None for r in sample.values())

    def stats(used: list[int], peaks: list[int | None]) -> dict:
        known = [p for p in peaks if p is not None]
        return {
            "avg": sum(used) // len(used),
            "min": min(used),
            "max": max(used),
            "peak": max(known) if known else None,
            "samples": len(used),
        }

    result = {
        name: stats([r.used for r in readings], [r.peak for r in readings])
        for name, readings in per_name.items()
    }
    result[TOTAL] = stats(totals, total_peaks if any_peak else [None])
    result[TOTAL]["samples"] = len(totals)
    return result


def collect(
    sampler,
    seconds: float,
    interval: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[tuple[float, Sample]]:
    """Sample at t=0 and then every `interval` while the next sample still fits."""
    start = clock()
    points = [(0.0, sampler.sample())]
    while (clock() - start) + interval <= seconds + 1e-9:
        sleep(interval)
        points.append((clock() - start, sampler.sample()))
    return points


def _phase(name: str, points: Sequence[tuple[float, Sample]]) -> dict:
    return {
        "name": name,
        "seconds": round(points[-1][0], 1),
        "samples": len(points),
        "stats": summarise([sample for _, sample in points]),
    }


def _run_load(
    sampler, settings: Settings, clock
) -> tuple[list[tuple[float, Sample]], dict]:
    start = clock()
    proc = subprocess.Popen(settings.load_cmd, shell=True, start_new_session=True)
    points: list[tuple[float, Sample]] = []
    timed_out = False
    while True:
        points.append((clock() - start, sampler.sample()))
        try:
            proc.wait(timeout=settings.interval)
            break
        except subprocess.TimeoutExpired:
            if clock() - start >= settings.load_timeout:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                break
    points.append((clock() - start, sampler.sample()))
    info = {
        "command": settings.load_cmd,
        "exit_code": proc.returncode,
        "timed_out": timed_out,
        "seconds": round(clock() - start, 1),
    }
    return points, info


def _git_info(cwd: Path) -> dict:
    def git(*args: str) -> str | None:
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.strip() if result.returncode == 0 else None

    status = git("status", "--porcelain")
    return {
        "sha": git("rev-parse", "HEAD"),
        "dirty": None if status is None else bool(status),
    }


def _host_info() -> dict:
    mem_total = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem_total = int(line.split()[1]) * 1024
                break
    except (OSError, ValueError, IndexError):
        pass
    return {
        "cpus": os.cpu_count(),
        "mem_total": mem_total,
        "kernel": platform.release(),
    }


def run_measurement(
    sampler,
    settings: Settings,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    started = datetime.now(UTC)
    sleep(settings.settle)
    phases = [
        _phase(
            "idle",
            collect(
                sampler, settings.idle, settings.interval, clock=clock, sleep=sleep
            ),
        )
    ]
    load = None
    if settings.load_cmd:
        points, load = _run_load(sampler, settings, clock)
        phases.append(_phase("load", points))
        sleep(settings.post_settle)
        phases.append(
            _phase(
                "after",
                collect(
                    sampler, settings.idle, settings.interval, clock=clock, sleep=sleep
                ),
            )
        )
    report = {
        "label": settings.label,
        "source": sampler.source,
        "images": dict(getattr(sampler, "images", {})),
        "started_at": started.isoformat(),
        "git": _git_info(Path(__file__).resolve().parents[2]),
        "host": _host_info(),
        "settings": asdict(settings),
        "phases": phases,
        "unmatched": sampler.unmatched(),
        "multiple": sampler.multiple(),
        "memory_kind": getattr(sampler, "memory_kind", None),
    }
    if load is not None:
        report["load"] = load
    return report


def _mib(value: int | None) -> str:
    return _DASH if value is None else f"{value / MIB:.1f}"


def _stat(report: Mapping, phase: str, name: str, key: str) -> int | None:
    for item in report["phases"]:
        if item["name"] == phase:
            return item["stats"].get(name, {}).get(key)
    return None


def _names(report: Mapping) -> list[str]:
    seen: list[str] = []
    for item in report["phases"]:
        for name in item["stats"]:
            if name != TOTAL and name not in seen:
                seen.append(name)
    return [*seen, TOTAL]


def _has_phase(report: Mapping, phase: str) -> bool:
    return any(item["name"] == phase for item in report["phases"])


def _overall_peak(report: Mapping, name: str) -> int | None:
    peaks = [
        item["stats"][name]["peak"]
        for item in report["phases"]
        if name in item["stats"] and item["stats"][name]["peak"] is not None
    ]
    return max(peaks) if peaks else None


def _kind_text(report: Mapping) -> str:
    kind = report.get("memory_kind")
    if kind == "anon":
        return "anonymous memory (excludes page cache)"
    if kind == "current":
        return "cgroup usage (includes page cache)"
    if report.get("source") == "docker":
        return "as `docker stats` reports it (page cache partly excluded)"
    return "resident set size"


def render_markdown(report: Mapping) -> str:
    git = report.get("git") or {}
    sha = (git.get("sha") or "unknown")[:7]
    dirty = " (dirty)" if git.get("dirty") else ""
    host = report.get("host") or {}
    host_text = ""
    if host.get("mem_total"):
        host_text = (
            f", host {host.get('cpus')} CPU / {host['mem_total'] / 1024**3:.1f} GiB"
        )
    lines = [
        f"### {report.get('label') or 'measurement'}",
        "",
        (
            f"source `{report['source']}`, started {report['started_at']}, "
            f"git {sha}{dirty}{host_text}. Values are MiB, {_kind_text(report)}."
        ),
        "",
    ]
    for name in report.get("unmatched", []):
        lines.append(f"> WARNING: no process matched '{name}'; its row is missing.")
    for name, count in (report.get("multiple") or {}).items():
        lines.append(
            f"> WARNING: '{name}' matched {count} separate processes and their memory "
            "is summed. Narrow the pattern if you meant one."
        )
    if report.get("unmatched") or report.get("multiple"):
        lines.append("")
    with_load = _has_phase(report, "load")
    header = ["container", "idle avg", "idle max"]
    if with_load:
        header += ["load max", "after avg"]
    header.append("peak*")
    lines.append("| " + " | ".join(header) + " |")
    lines.append("|---|" + "---:|" * (len(header) - 1))
    for name in _names(report):
        cells = [f"**{name}**" if name == TOTAL else name]
        cells += [
            _mib(_stat(report, "idle", name, "avg")),
            _mib(_stat(report, "idle", name, "max")),
        ]
        if with_load:
            cells += [
                _mib(_stat(report, "load", name, "max")),
                _mib(_stat(report, "after", name, "avg")),
            ]
        cells.append(_mib(_overall_peak(report, name)))
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        (
            "\\* peak is the OS high-water mark since the process or container started "
            "(cgroup `memory.peak` or `VmHWM`), so it includes startup. "
            f"{_DASH} means not available."
        ),
    ]
    return "\n".join(lines) + "\n"


def _change(before: int | None, after: int | None) -> str:
    if before is None or after is None:
        return _DASH
    diff = (after - before) / MIB
    sign = _MINUS if diff < 0 else "+" if diff > 0 else ""
    percent = "n/a" if before == 0 else f"{abs(diff * MIB / before * 100):.0f}"
    pct_sign = _MINUS if diff < 0 else "+" if diff > 0 else ""
    return f"{sign}{abs(diff):.1f} ({pct_sign}{percent}%)"


def compare_markdown(before: Mapping, after: Mapping) -> str:
    with_load = _has_phase(before, "load") and _has_phase(after, "load")
    names = _names(before)
    names = [n for n in _names(after) if n not in names] + names
    names = [n for n in names if n != TOTAL] + [TOTAL]
    header = ["container", "idle avg before", "idle avg after", "change"]
    if with_load:
        header += ["load max before", "load max after", "change"]
    lines = [
        f"### {before.get('label') or 'before'} → {after.get('label') or 'after'}",
        "",
        "| " + " | ".join(header) + " |",
        "|---|" + "---:|" * (len(header) - 1),
    ]
    for name in names:
        row = [f"**{name}**" if name == TOTAL else name]
        for phase, key in (("idle", "avg"), ("load", "max")):
            if phase == "load" and not with_load:
                continue
            b, a = _stat(before, phase, name, key), _stat(after, phase, name, key)
            row += [_mib(b), _mib(a), _change(b, a)]
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines) + "\n"


def _group(text: str) -> tuple[str, str]:
    name, sep, pattern = text.partition("=")
    if not sep or not name or not pattern:
        raise argparse.ArgumentTypeError("expected NAME=REGEX")
    try:
        re.compile(pattern)
    except re.error as error:
        raise argparse.ArgumentTypeError(f"bad regex: {error}") from error
    return name, pattern


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="mode", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--interval", type=float, default=5.0, help="seconds between samples"
        )
        p.add_argument(
            "--settle", type=float, default=60.0, help="wait before the idle window"
        )
        p.add_argument(
            "--idle", type=float, default=120.0, help="length of the idle window"
        )
        p.add_argument(
            "--post-settle",
            type=float,
            default=30.0,
            help="wait before the after window",
        )
        p.add_argument("--load-cmd", help="shell command to run while sampling")
        p.add_argument("--load-timeout", type=float, default=1800.0)
        p.add_argument("--label", default="")
        p.add_argument(
            "--out", type=Path, help="write JSON here and Markdown next to it"
        )

    docker = sub.add_parser("docker", help="sample running containers")
    docker.add_argument("--project", help="compose project name to include")
    docker.add_argument(
        "--only", action="append", default=[], help="compose service to include"
    )
    docker.add_argument(
        "--memory-kind",
        choices=MEMORY_KINDS,
        default="docker_stats",
        help="docker_stats (default), anon (process memory, stable) or current (includes page cache)",
    )
    docker.add_argument(
        "--also-label",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="also include containers with this label, summed into one row "
        "(for example agentteam.sandbox=1)",
    )
    common(docker)

    proc = sub.add_parser("proc", help="sample process groups from /proc")
    proc.add_argument(
        "--group", action="append", type=_group, required=True, metavar="NAME=REGEX"
    )
    common(proc)

    compare = sub.add_parser("compare", help="compare two JSON reports")
    compare.add_argument("before", type=Path)
    compare.add_argument("after", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.mode == "compare":
        before, after = (
            json.loads(path.read_text()) for path in (args.before, args.after)
        )
        print(compare_markdown(before, after), end="")
        return 0
    settings = Settings(
        interval=args.interval,
        settle=args.settle,
        idle=args.idle,
        post_settle=args.post_settle,
        load_cmd=args.load_cmd,
        load_timeout=args.load_timeout,
        label=args.label,
    )
    if args.mode == "docker":
        sampler = DockerSampler(
            project=args.project,
            only=args.only,
            also_labels=args.also_label,
            memory_kind=args.memory_kind,
        )
    else:
        sampler = ProcSampler(dict(args.group))
    report = run_measurement(sampler, settings)
    text = render_markdown(report)
    for name in report["unmatched"]:
        print(f"warning: no process matched '{name}'", file=sys.stderr)
    for name, count in report["multiple"].items():
        print(
            f"warning: '{name}' matched {count} separate processes; their memory is summed",
            file=sys.stderr,
        )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
        args.out.with_suffix(".md").write_text(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
