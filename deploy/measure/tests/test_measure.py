import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import ClassVar

import pytest

from deploy.measure import measure
from deploy.measure.measure import MIB, TOTAL, Reading


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ScriptedSampler:
    """Returns one pre-built sample per call, repeating the last one."""

    source = "docker"
    images: ClassVar[dict[str, str]] = {"xtdb": "ghcr.io/xtdb/xtdb:2.1.1"}

    def __init__(self, samples):
        self.samples = list(samples)
        self.calls = 0
        self.patterns = {}

    def sample(self):
        index = min(self.calls, len(self.samples) - 1)
        self.calls += 1
        return self.samples[index]

    def unmatched(self):
        return []

    def multiple(self):
        return {}


def mib(value):
    return int(value * MIB)


def test_parse_size_handles_binary_and_decimal_units():
    assert measure.parse_size("0B") == 0
    assert measure.parse_size("540.3MiB") == int(540.3 * MIB)
    assert measure.parse_size("1.5GiB") == int(1.5 * 1024**3)
    assert measure.parse_size("12.5kB") == 12500
    assert measure.parse_size("1GB") == 10**9
    assert measure.parse_size(" 64 KiB ") == 64 * 1024


@pytest.mark.parametrize("text", ["", "MiB", "12", "12 parsecs", "--"])
def test_parse_size_rejects_garbage(text):
    with pytest.raises(ValueError):
        measure.parse_size(text)


def test_parse_docker_stats_takes_the_usage_half_of_mem_usage():
    output = "\n".join(
        [
            json.dumps({"Name": "deploy-xtdb-1", "MemUsage": "236.4MiB / 15.48GiB"}),
            "",
            json.dumps({"Name": "deploy-restate-1", "MemUsage": "163.1MiB / 15.48GiB"}),
        ]
    )
    assert measure.parse_docker_stats(output) == {
        "deploy-xtdb-1": int(236.4 * MIB),
        "deploy-restate-1": int(163.1 * MIB),
    }


def test_parse_docker_stats_fails_loudly_on_a_bad_line():
    with pytest.raises(ValueError):
        measure.parse_docker_stats("WARNING: something on stdout")


def test_parse_docker_ps_reads_compose_labels_and_images():
    line = json.dumps(
        {
            "ID": "abc123",
            "Names": "deploy-xtdb-1",
            "Image": "ghcr.io/xtdb/xtdb:2.1.1",
            "Labels": "a=b,com.docker.compose.project=deploy,com.docker.compose.service=xtdb",
        }
    )
    other = json.dumps({"ID": "ff", "Names": "stray", "Image": "nginx", "Labels": ""})
    info = measure.parse_docker_ps(line + "\n" + other)
    assert info["deploy-xtdb-1"] == {
        "id": "abc123",
        "image": "ghcr.io/xtdb/xtdb:2.1.1",
        "service": "xtdb",
        "project": "deploy",
        "labels": {
            "a": "b",
            "com.docker.compose.project": "deploy",
            "com.docker.compose.service": "xtdb",
        },
    }
    assert info["stray"]["service"] == "stray"
    assert info["stray"]["project"] == ""


def test_docker_sampler_labels_by_service_and_filters_by_project_and_only():
    stats = "\n".join(
        json.dumps({"Name": name, "MemUsage": usage})
        for name, usage in [
            ("deploy-xtdb-1", "200MiB / 8GiB"),
            ("deploy-restate-1", "100MiB / 8GiB"),
            ("stray", "999MiB / 8GiB"),
        ]
    )
    ps = "\n".join(
        json.dumps(row)
        for row in [
            {
                "ID": "1",
                "Names": "deploy-xtdb-1",
                "Image": "xtdb:2",
                "Labels": "com.docker.compose.project=deploy,com.docker.compose.service=xtdb",
            },
            {
                "ID": "2",
                "Names": "deploy-restate-1",
                "Image": "restate:1",
                "Labels": "com.docker.compose.project=deploy,com.docker.compose.service=restate",
            },
            {"ID": "3", "Names": "stray", "Image": "nginx", "Labels": ""},
        ]
    )

    def runner(argv):
        return stats if argv[1] == "stats" else ps

    everything = measure.DockerSampler(runner=runner, cgroup_root=Path("/nonexistent"))
    assert sorted(everything.sample()) == ["restate", "stray", "xtdb"]

    project = measure.DockerSampler(
        project="deploy", runner=runner, cgroup_root=Path("/nonexistent")
    )
    assert sorted(project.sample()) == ["restate", "xtdb"]
    assert project.images == {"xtdb": "xtdb:2", "restate": "restate:1"}

    only = measure.DockerSampler(
        project="deploy",
        only=("xtdb",),
        runner=runner,
        cgroup_root=Path("/nonexistent"),
    )
    assert list(only.sample()) == ["xtdb"]
    assert only.sample()["xtdb"].used == 200 * MIB


def test_docker_sampler_skips_a_container_that_stops_between_the_two_calls():
    stats = json.dumps({"Name": "gone", "MemUsage": "5MiB / 8GiB"})

    def runner(argv):
        return stats if argv[1] == "stats" else ""

    sampler = measure.DockerSampler(runner=runner, cgroup_root=Path("/nonexistent"))
    assert sampler.sample() == {}


def test_read_cgroup_peak_finds_systemd_and_cgroupfs_layouts(tmp_path):
    systemd = tmp_path / "system.slice" / "docker-aaa.scope"
    systemd.mkdir(parents=True)
    (systemd / "memory.peak").write_text("12345\n")
    cgroupfs = tmp_path / "docker" / "bbb"
    cgroupfs.mkdir(parents=True)
    (cgroupfs / "memory.peak").write_text("678\n")

    assert measure.read_cgroup_peak("aaa", tmp_path) == 12345
    assert measure.read_cgroup_peak("bbb", tmp_path) == 678
    assert measure.read_cgroup_peak("missing", tmp_path) is None


def make_proc(root, pid, cmdline, rss_kb, hwm_kb, ppid=1):
    directory = root / str(pid)
    directory.mkdir()
    (directory / "cmdline").write_bytes("\0".join(cmdline).encode() + b"\0")
    (directory / "status").write_text(
        f"Name:\tx\nVmHWM:\t{hwm_kb} kB\nVmRSS:\t{rss_kb} kB\nThreads:\t3\n"
    )
    (directory / "stat").write_text(f"{pid} (x) S {ppid} 0 0\n")


def test_proc_sampler_sums_matching_processes_and_skips_itself_and_its_parents(
    tmp_path,
):
    make_proc(tmp_path, 10, ["java", "-jar", "xtdb-standalone.jar"], 200_000, 240_000)
    make_proc(tmp_path, 11, ["java", "-jar", "xtdb-standalone.jar"], 1_000, 2_000)
    make_proc(tmp_path, 20, ["restate-server", "--node-name=x"], 150_000, 160_000)
    make_proc(
        tmp_path, 30, ["bash", "-c", "measure --group xtdb=java.*xtdb"], 4_000, 4_000
    )
    make_proc(
        tmp_path,
        31,
        ["python", "measure.py", "xtdb=java.*xtdb"],
        30_000,
        30_000,
        ppid=30,
    )
    (tmp_path / "99").mkdir()  # kernel thread: no cmdline, no status
    (tmp_path / "99" / "cmdline").write_bytes(b"")
    (tmp_path / "self").mkdir()  # non-numeric entries are ignored

    sampler = measure.ProcSampler(
        {"xtdb": "java.*xtdb", "restate": "restate-server"},
        proc_root=tmp_path,
        self_pid=31,
    )
    sample = sampler.sample()

    assert sample["xtdb"] == Reading(201_000 * 1024, 242_000 * 1024)
    assert sample["restate"] == Reading(150_000 * 1024, 160_000 * 1024)
    assert sampler.unmatched() == []


def test_proc_sampler_survives_a_process_that_exits_mid_scan(tmp_path):
    make_proc(tmp_path, 10, ["restate-server"], 100, 100)
    (tmp_path / "11").mkdir()
    (tmp_path / "11" / "cmdline").write_bytes(b"restate-server\0")  # status vanished

    sampler = measure.ProcSampler(
        {"restate": "restate-server"}, proc_root=tmp_path, self_pid=1
    )
    assert sampler.sample()["restate"].used == 100 * 1024


def test_proc_sampler_reports_groups_that_never_matched(tmp_path):
    make_proc(tmp_path, 10, ["restate-server"], 100, 100)
    sampler = measure.ProcSampler(
        {"restate": "restate-server", "xtdb": "xtdb"}, proc_root=tmp_path, self_pid=1
    )
    sampler.sample()
    assert sampler.unmatched() == ["xtdb"]


def test_summarise_total_is_sample_wise_not_a_sum_of_maxima():
    samples = [
        {"a": Reading(mib(100)), "b": Reading(mib(10))},
        {"a": Reading(mib(10)), "b": Reading(mib(100))},
    ]
    stats = measure.summarise(samples)

    assert stats["a"]["max"] == mib(100)
    assert stats["b"]["max"] == mib(100)
    assert stats[TOTAL]["max"] == mib(110)  # not 200
    assert stats[TOTAL]["avg"] == mib(110)
    assert stats["a"]["avg"] == mib(55)


def test_summarise_handles_names_that_appear_late_and_peaks():
    samples = [
        {"a": Reading(mib(10), mib(30))},
        {"a": Reading(mib(20), mib(50)), "b": Reading(mib(5), mib(6))},
    ]
    stats = measure.summarise(samples)

    assert stats["b"]["samples"] == 1
    assert stats["a"]["peak"] == mib(50)
    assert stats[TOTAL]["peak"] == mib(56)
    assert measure.summarise([{"a": Reading(1)}])["a"]["peak"] is None


def test_collect_takes_samples_at_the_interval_and_always_at_least_one():
    clock = FakeClock()
    sampler = ScriptedSampler([{"a": Reading(1)}])

    points = measure.collect(
        sampler, seconds=10, interval=5, clock=clock, sleep=clock.sleep
    )
    assert [round(t) for t, _ in points] == [0, 5, 10]

    clock = FakeClock()
    points = measure.collect(
        sampler, seconds=0, interval=5, clock=clock, sleep=clock.sleep
    )
    assert len(points) == 1


def test_run_measurement_without_load_has_only_an_idle_phase():
    clock = FakeClock()
    sampler = ScriptedSampler([{"xtdb": Reading(mib(240))}])
    settings = measure.Settings(
        interval=5, settle=30, idle=10, post_settle=0, label="t"
    )

    report = measure.run_measurement(sampler, settings, clock=clock, sleep=clock.sleep)

    assert [p["name"] for p in report["phases"]] == ["idle"]
    assert report["phases"][0]["stats"]["xtdb"]["avg"] == mib(240)
    assert report["source"] == "docker"
    assert report["images"] == {"xtdb": "ghcr.io/xtdb/xtdb:2.1.1"}
    assert clock.now >= 30  # the settle time was waited


def test_run_measurement_with_load_records_the_load_and_the_after_window():
    sampler = ScriptedSampler(
        [
            {"xtdb": Reading(mib(240))},
            {"xtdb": Reading(mib(240))},
            {"xtdb": Reading(mib(300))},
            {"xtdb": Reading(mib(260))},
        ]
    )
    settings = measure.Settings(
        interval=0.05,
        settle=0,
        idle=0,
        post_settle=0,
        load_cmd=f'{sys.executable} -c "import time; time.sleep(0.4)"',
        label="t",
    )

    report = measure.run_measurement(sampler, settings)

    assert [p["name"] for p in report["phases"]] == ["idle", "load", "after"]
    assert report["load"]["exit_code"] == 0
    assert report["load"]["timed_out"] is False
    load = report["phases"][1]["stats"]["xtdb"]
    assert load["max"] >= mib(240)


def test_run_load_kills_a_command_that_exceeds_the_timeout():
    sampler = ScriptedSampler([{"a": Reading(1)}])
    settings = measure.Settings(
        interval=0.05,
        settle=0,
        idle=0,
        post_settle=0,
        load_cmd=f'{sys.executable} -c "import time; time.sleep(30)"',
        load_timeout=0.3,
        label="t",
    )

    report = measure.run_measurement(sampler, settings)

    assert report["load"]["timed_out"] is True
    assert report["load"]["seconds"] < 10


def report_fixture(label, idle_avg, idle_max, load_max=None, after_avg=None):
    def stats(avg, high):
        return {
            "avg": mib(avg),
            "max": mib(high),
            "min": mib(avg),
            "peak": None,
            "samples": 3,
        }

    phases = [
        {
            "name": "idle",
            "seconds": 10,
            "samples": 3,
            "stats": {
                "xtdb": stats(idle_avg, idle_max),
                TOTAL: stats(idle_avg, idle_max),
            },
        }
    ]
    if load_max is not None:
        phases.append(
            {
                "name": "load",
                "seconds": 60,
                "samples": 5,
                "stats": {
                    "xtdb": stats(load_max, load_max),
                    TOTAL: stats(load_max, load_max),
                },
            }
        )
        phases.append(
            {
                "name": "after",
                "seconds": 10,
                "samples": 3,
                "stats": {
                    "xtdb": stats(after_avg, after_avg),
                    TOTAL: stats(after_avg, after_avg),
                },
            }
        )
    return {
        "label": label,
        "source": "proc",
        "started_at": "2026-12-25T12:00:00+00:00",
        "git": {"sha": "abcdef1234567890", "dirty": True},
        "settings": {"interval": 5, "settle": 60, "idle": 120},
        "phases": phases,
        "unmatched": [],
    }


def test_render_markdown_shows_mib_columns_for_the_phases_that_ran():
    text = measure.render_markdown(report_fixture("before", 540.0, 545.5, 600.0, 560.0))

    assert "| container | idle avg | idle max | load max | after avg | peak* |" in text
    assert "| xtdb | 540.0 | 545.5 | 600.0 | 560.0 | — |" in text
    assert "| **TOTAL** | 540.0 | 545.5 | 600.0 | 560.0 | — |" in text
    assert "abcdef1" in text and "dirty" in text

    idle_only = measure.render_markdown(report_fixture("x", 10, 11))
    assert "load max" not in idle_only


def test_render_markdown_warns_about_groups_that_matched_nothing():
    report = report_fixture("x", 10, 11)
    report["unmatched"] = ["restate"]
    assert "no process matched 'restate'" in measure.render_markdown(report)


def test_compare_markdown_reports_change_in_mib_and_percent():
    before = report_fixture("before", 540.0, 545.0, 600.0, 560.0)
    after = report_fixture("after", 270.0, 280.0, 300.0, 280.0)

    text = measure.compare_markdown(before, after)

    assert (
        "| xtdb | 540.0 | 270.0 | −270.0 (−50%) | 600.0 | 300.0 | −300.0 (−50%) |"
        in text
    )
    assert "| **TOTAL** |" in text


def test_compare_markdown_marks_containers_present_on_one_side_only():
    before = report_fixture("before", 100.0, 100.0)
    after = report_fixture("after", 100.0, 100.0)
    after["phases"][0]["stats"]["backend"] = after["phases"][0]["stats"]["xtdb"]
    text = measure.compare_markdown(before, after)
    assert "| backend | — | 100.0 |" in text


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_proc_mode_end_to_end_measures_a_real_process(tmp_path):
    marker = f"agentteam-measure-{uuid.uuid4().hex}"
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", marker],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    out = tmp_path / "report.json"
    try:
        code = measure.main(
            [
                "proc",
                "--group",
                f"probe={marker}",
                "--interval",
                "0.05",
                "--settle",
                "0",
                "--idle",
                "0.2",
                "--label",
                "e2e",
                "--out",
                str(out),
            ]
        )
    finally:
        child.kill()
        child.wait()

    assert code == 0
    report = json.loads(out.read_text())
    stats = report["phases"][0]["stats"]["probe"]
    assert stats["avg"] > 1_000_000  # a real python process is more than 1 MB
    assert stats["peak"] >= stats["max"] - 256 * 1024
    assert report["unmatched"] == []
    assert out.with_suffix(".md").read_text().startswith("### e2e")


@pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")
def test_proc_mode_warns_and_still_writes_when_nothing_matches(tmp_path, capsys):
    out = tmp_path / "report.json"
    code = measure.main(
        [
            "proc",
            "--group",
            f"ghost=agentteam-no-such-process-{uuid.uuid4().hex}",
            "--interval",
            "0.05",
            "--settle",
            "0",
            "--idle",
            "0",
            "--out",
            str(out),
        ]
    )
    assert code == 0
    assert json.loads(out.read_text())["unmatched"] == ["ghost"]
    assert "no process matched 'ghost'" in capsys.readouterr().err


def test_compare_subcommand_prints_a_table(tmp_path, capsys):
    before, after = tmp_path / "a.json", tmp_path / "b.json"
    before.write_text(json.dumps(report_fixture("before", 540.0, 545.0)))
    after.write_text(json.dumps(report_fixture("after", 270.0, 280.0)))

    assert measure.main(["compare", str(before), str(after)]) == 0
    assert "−270.0 (−50%)" in capsys.readouterr().out


def test_group_argument_requires_name_and_pattern():
    with pytest.raises(SystemExit):
        measure.main(["proc", "--group", "no-equals-sign", "--out", os.devnull])


def test_proc_sampler_reports_a_group_that_matched_several_unrelated_processes(
    tmp_path,
):
    """Two XTDB instances matched by one pattern are summed. That is easy to miss."""
    make_proc(
        tmp_path, 10, ["java", "-jar", "xtdb.jar", "-f", "a.yaml"], 100_000, 100_000
    )
    make_proc(
        tmp_path, 11, ["java", "-jar", "xtdb.jar", "-f", "b.yaml"], 100_000, 100_000
    )
    make_proc(tmp_path, 20, ["restate-server"], 50_000, 50_000)
    sampler = measure.ProcSampler(
        {"xtdb": "xtdb.jar", "restate": "restate-server"},
        proc_root=tmp_path,
        self_pid=1,
    )

    sampler.sample()

    assert sampler.multiple() == {"xtdb": 2}


def test_proc_sampler_does_not_flag_a_worker_child_of_the_same_process(tmp_path):
    make_proc(tmp_path, 10, ["python", "-m", "runner"], 80_000, 80_000)
    make_proc(tmp_path, 11, ["python", "-m", "runner"], 10_000, 10_000, ppid=10)
    sampler = measure.ProcSampler({"backend": "runner"}, proc_root=tmp_path, self_pid=1)

    sampler.sample()

    assert sampler.multiple() == {}


def test_main_warns_when_a_group_matched_more_than_one_process(tmp_path, capsys):
    marker = f"agentteam-measure-{uuid.uuid4().hex}"
    children = [
        subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", marker, str(n)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for n in range(2)
    ]
    out = tmp_path / "report.json"
    try:
        measure.main(
            [
                "proc",
                "--group",
                f"probe={marker}",
                "--interval",
                "0.05",
                "--settle",
                "0",
                "--idle",
                "0.1",
                "--out",
                str(out),
            ]
        )
    finally:
        for child in children:
            child.kill()
            child.wait()

    assert json.loads(out.read_text())["multiple"] == {"probe": 2}
    assert "'probe' matched 2 separate processes" in capsys.readouterr().err
    assert "matched 2 separate processes" in out.with_suffix(".md").read_text()


def test_parse_docker_ps_keeps_every_label():
    line = json.dumps(
        {
            "ID": "abc",
            "Names": "brave_wing",
            "Image": "agentteam-sandbox:py312",
            "Labels": "agentteam.sandbox=1,other=x",
        }
    )
    assert measure.parse_docker_ps(line)["brave_wing"]["labels"] == {
        "agentteam.sandbox": "1",
        "other": "x",
    }


def test_docker_sampler_includes_labelled_containers_outside_the_compose_project():
    stats = "\n".join(
        json.dumps({"Name": name, "MemUsage": usage})
        for name, usage in [
            ("deploy-xtdb-1", "200MiB / 8GiB"),
            ("brave_wing", "50MiB / 8GiB"),
            ("calm_owl", "40MiB / 8GiB"),
            ("unrelated", "900MiB / 8GiB"),
        ]
    )
    ps = "\n".join(
        json.dumps(row)
        for row in [
            {
                "ID": "1",
                "Names": "deploy-xtdb-1",
                "Image": "xtdb",
                "Labels": "com.docker.compose.project=deploy,com.docker.compose.service=xtdb",
            },
            {
                "ID": "2",
                "Names": "brave_wing",
                "Image": "sbx",
                "Labels": "agentteam.sandbox=1",
            },
            {
                "ID": "3",
                "Names": "calm_owl",
                "Image": "sbx",
                "Labels": "agentteam.sandbox=1",
            },
            {"ID": "4", "Names": "unrelated", "Image": "nginx", "Labels": ""},
        ]
    )

    def runner(argv):
        return stats if argv[1] == "stats" else ps

    sampler = measure.DockerSampler(
        project="deploy",
        also_labels=("agentteam.sandbox=1",),
        runner=runner,
        cgroup_root=Path("/nonexistent"),
    )
    sample = sampler.sample()

    assert sorted(sample) == ["sandbox", "xtdb"]
    assert sample["sandbox"].used == 90 * MIB  # both labelled containers, summed
    assert sample["xtdb"].used == 200 * MIB
    assert "unrelated" not in sample


def test_docker_command_line_accepts_the_options_main_reads(monkeypatch, tmp_path):
    """Drives the real argument parser, not just the classes behind it."""
    seen = {}

    class FakeDocker:
        source = "docker"
        images: ClassVar[dict[str, str]] = {}

        def __init__(
            self, project=None, only=(), also_labels=(), memory_kind="docker_stats"
        ):
            seen.update(project=project, only=list(only), also_labels=list(also_labels))

        def sample(self):
            return {"backend": Reading(mib(10))}

        def unmatched(self):
            return []

        def multiple(self):
            return {}

    monkeypatch.setattr(measure, "DockerSampler", FakeDocker)
    out = tmp_path / "r.json"

    code = measure.main(
        [
            "docker",
            "--project",
            "agentlive",
            "--only",
            "backend",
            "--also-label",
            "agentteam.sandbox=1",
            "--also-label",
            "x=y",
            "--settle",
            "0",
            "--idle",
            "0",
            "--out",
            str(out),
        ]
    )

    assert code == 0
    assert seen == {
        "project": "agentlive",
        "only": ["backend"],
        "also_labels": ["agentteam.sandbox=1", "x=y"],
    }


MEMORY_STAT = """\
anon 241172480
file 138412032
kernel_stack 1253376
slab 1126400
shmem 0
file_mapped 22937600
active_file 106217472
inactive_file 32194560
"""


def test_parse_memory_stat_reads_every_key_value_line():
    stat = measure.parse_memory_stat(MEMORY_STAT)

    assert stat["anon"] == 241172480
    assert stat["inactive_file"] == 32194560
    assert stat["file_mapped"] == 22937600


def test_parse_memory_stat_ignores_blank_and_malformed_lines():
    assert measure.parse_memory_stat("anon 5\n\nnot a pair\nfile x\nslab 7\n") == {
        "anon": 5,
        "slab": 7,
    }


def _kind_runner(calls):
    stats = json.dumps({"Name": "deploy-xtdb-1", "MemUsage": "345MiB / 8GiB"})
    ps = json.dumps(
        {
            "ID": "1",
            "Names": "deploy-xtdb-1",
            "Image": "x",
            "Labels": "com.docker.compose.project=deploy,com.docker.compose.service=xtdb",
        }
    )

    def runner(argv):
        calls.append(list(argv))
        if argv[1] == "stats":
            return stats
        if argv[1] == "ps":
            return ps
        assert argv[1] == "exec", argv
        return MEMORY_STAT

    return runner


def test_the_default_kind_is_docker_stats_and_never_execs_into_a_container():
    calls = []
    sampler = measure.DockerSampler(
        runner=_kind_runner(calls), cgroup_root=Path("/nonexistent")
    )

    assert sampler.sample()["xtdb"].used == 345 * MIB
    assert not [c for c in calls if c[1] == "exec"]


def test_the_anon_kind_reports_anonymous_memory_from_the_containers_cgroup():
    calls = []
    sampler = measure.DockerSampler(
        memory_kind="anon", runner=_kind_runner(calls), cgroup_root=Path("/nonexistent")
    )

    assert sampler.sample()["xtdb"].used == 241172480
    exec_call = next(c for c in calls if c[1] == "exec")
    assert exec_call[2:] == ["deploy-xtdb-1", "cat", "/sys/fs/cgroup/memory.stat"]


def test_the_current_kind_adds_the_page_cache_back_to_docker_stats():
    sampler = measure.DockerSampler(
        memory_kind="current", runner=_kind_runner([]), cgroup_root=Path("/nonexistent")
    )

    # anon + file + kernel_stack + slab: what the cgroup is charged, cache included
    assert sampler.sample()["xtdb"].used == 241172480 + 138412032 + 1253376 + 1126400


def test_an_unknown_memory_kind_is_rejected():
    with pytest.raises(ValueError, match="memory_kind"):
        measure.DockerSampler(memory_kind="rss")


def test_a_container_without_a_readable_memory_stat_fails_loudly():
    def runner(argv):
        if argv[1] == "exec":
            raise RuntimeError("docker exec failed: no such file")
        return _kind_runner([])(argv)

    sampler = measure.DockerSampler(
        memory_kind="anon", runner=runner, cgroup_root=Path("/nonexistent")
    )

    with pytest.raises(RuntimeError, match="memory.stat"):
        sampler.sample()


def test_the_report_and_table_say_which_kind_was_measured():
    report = report_fixture("x", 10, 11)
    report["memory_kind"] = "anon"

    text = measure.render_markdown(report)

    assert "anonymous memory" in text and "excludes page cache" in text
    docker_report = report_fixture("y", 10, 11)
    docker_report["source"] = "docker"
    assert "`docker stats`" in measure.render_markdown(docker_report)
    assert "resident set size" in measure.render_markdown(report_fixture("z", 10, 11))


def test_the_docker_command_line_accepts_memory_kind(monkeypatch, tmp_path):
    seen = {}

    class Fake:
        source = "docker"
        images: ClassVar[dict[str, str]] = {}

        def __init__(self, **kwargs):
            seen.update(kwargs)
            self.memory_kind = kwargs["memory_kind"]

        def sample(self):
            return {"a": Reading(mib(1))}

        def unmatched(self):
            return []

        def multiple(self):
            return {}

    monkeypatch.setattr(measure, "DockerSampler", Fake)
    out = tmp_path / "r.json"

    code = measure.main(
        [
            "docker",
            "--memory-kind",
            "anon",
            "--settle",
            "0",
            "--idle",
            "0",
            "--out",
            str(out),
        ]
    )

    assert code == 0 and seen["memory_kind"] == "anon"
    assert json.loads(out.read_text())["memory_kind"] == "anon"
