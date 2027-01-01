import importlib.machinery
import importlib.util
import io
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "guest" / "gpu-processes"
loader = importlib.machinery.SourceFileLoader("gpu_processes", str(SCRIPT))
collector = importlib.util.module_from_spec(
    importlib.util.spec_from_loader(loader.name, loader)
)
sys.dont_write_bytecode = True
loader.exec_module(collector)

NOW = 1_800_000_000_000_000
NA_UINT = 2**32 - 1


class Value:
    def __init__(self, **fields):
        self.__dict__.update(fields)


class NVMLError(Exception):
    def __init__(self, value):
        super().__init__(value)
        self.value = value


class FakeNvml:
    """The part of the pynvml module that the collector uses."""

    NVMLError = NVMLError
    NVML_ERROR_NOT_SUPPORTED = 3
    NVML_ERROR_NOT_FOUND = 6
    NVML_ERROR_INSUFFICIENT_SIZE = 7
    NVML_ERROR_UNKNOWN = 999
    NVML_FEATURE_ENABLED = 1
    NVML_VALUE_NOT_AVAILABLE_uint = Value(value=NA_UINT)

    def __init__(
        self, gpus=((),), graphics=None, samples=(), stats=None, fail=None
    ):
        self.gpus = [list(processes) for processes in gpus]
        self.graphics = graphics or [[] for _ in self.gpus]
        self.samples = list(samples)
        self.stats = stats or {}
        self.fail = dict(fail or {})
        self.accounting_enabled = []

    def _check(self, function):
        """Fails with the error, or with the next of a list of errors until it is empty."""
        failure = self.fail.get(function)
        if isinstance(failure, list):
            failure = failure.pop(0) if failure else None
        if failure is not None:
            raise NVMLError(failure)

    def nvmlInit(self):
        self._check("nvmlInit")

    def nvmlShutdown(self):
        pass

    def nvmlDeviceGetCount(self):
        return len(self.gpus)

    def nvmlDeviceGetHandleByIndex(self, index):
        return index

    def nvmlDeviceGetComputeRunningProcesses(self, gpu):
        self._check("nvmlDeviceGetComputeRunningProcesses")
        return [Value(pid=pid, usedGpuMemory=memory) for pid, memory in self.gpus[gpu]]

    def nvmlDeviceGetGraphicsRunningProcesses(self, gpu):
        self._check("nvmlDeviceGetGraphicsRunningProcesses")
        return [
            Value(pid=pid, usedGpuMemory=memory) for pid, memory in self.graphics[gpu]
        ]

    def nvmlDeviceGetProcessUtilization(self, gpu, since):
        self._check("nvmlDeviceGetProcessUtilization")
        self.since = since
        return [Value(pid=pid, smUtil=util) for pid, util in self.samples]

    def nvmlDeviceGetAccountingMode(self, gpu):
        self._check("nvmlDeviceGetAccountingMode")
        return 0

    def nvmlDeviceSetAccountingMode(self, gpu, mode):
        self._check("nvmlDeviceSetAccountingMode")
        self.accounting_enabled.append((gpu, mode))

    def nvmlDeviceGetAccountingStats(self, gpu, pid):
        self._check("nvmlDeviceGetAccountingStats")
        if pid not in self.stats:
            raise NVMLError(self.NVML_ERROR_NOT_FOUND)
        if isinstance(self.stats[pid], Exception):
            raise self.stats[pid]
        return Value(**self.stats[pid])


def stats(util=40, peak=3000, seconds=120, running=1):
    return dict(
        gpuUtilization=util,
        maxMemoryUsage=peak,
        startTime=NOW - seconds * 1_000_000,
        time=0,
        isRunning=running,
    )


def proc_tree(root, processes):
    """{pid: (target of exe or None, content of comm or None)}"""
    for pid, (exe, comm) in processes.items():
        directory = os.path.join(os.fsencode(root), str(pid).encode())
        os.mkdir(directory)
        if exe is not None:
            os.symlink(os.fsencode(exe), os.path.join(directory, b"exe"))
        if comm is not None:
            with open(os.path.join(directory, b"comm"), "wb") as stream:
                stream.write(os.fsencode(comm) + b"\n")


def collect(fake, processes=None):
    with tempfile.TemporaryDirectory() as proc:
        if processes is None:
            pids = {pid for gpu in fake.gpus + fake.graphics for pid, _ in gpu}
            processes = {pid: ("/usr/bin/python3", "python3") for pid in pids}
        proc_tree(proc, processes)
        return collector.collect(collector.Nvml(fake), NOW, proc)


def series(text, metric):
    return [
        line for line in text.splitlines() if re.match(rf"{metric}(\{{| )", line)
    ]


PER_PROCESS = (
    "nvidia_gpu_process_memory_bytes",
    "nvidia_gpu_process_sm_utilization_ratio",
    "nvidia_gpu_process_lifetime_utilization_ratio",
    "nvidia_gpu_process_peak_memory_bytes",
    "nvidia_gpu_process_run_seconds",
)
SAMPLE = re.compile(
    r"[a-z_]+(\{(gpu|pid|name)=\"[A-Za-z0-9._+-]*\""
    r"(,(gpu|pid|name)=\"[A-Za-z0-9._+-]*\")*\})? [0-9.e+-]+"
)


class CollectTest(unittest.TestCase):
    def assert_well_formed(self, text):
        self.assertTrue(text.endswith("\n"))
        lines = [line for line in text.splitlines() if not line.startswith("# ")]
        for line in lines:
            self.assertRegex(line, f"^{SAMPLE.pattern}$")
        keys = [line.rsplit(" ", 1)[0] for line in lines]
        self.assertEqual(len(keys), len(set(keys)))

    def test_two_processes_exact_text(self):
        fake = FakeNvml(
            gpus=[[(200, 1000), (100, 2000)]],
            samples=[(100, 50), (100, 70)],
            stats={100: stats(), 200: stats(util=5, peak=1500, seconds=30)},
        )
        self.assertEqual(
            collect(
                fake,
                {100: ("/usr/bin/python3", "python3"), 200: ("/opt/train", "train")},
            ),
            """\
# HELP nvidia_gpu_process_collector_success Whether the last collection from NVML succeeded.
# TYPE nvidia_gpu_process_collector_success gauge
nvidia_gpu_process_collector_success 1
# HELP nvidia_gpu_processes Processes with a context on the GPU.
# TYPE nvidia_gpu_processes gauge
nvidia_gpu_processes{gpu="0"} 2
# HELP nvidia_gpu_process_memory_bytes GPU memory the process holds.
# TYPE nvidia_gpu_process_memory_bytes gauge
nvidia_gpu_process_memory_bytes{gpu="0",pid="100",name="python3"} 2000
nvidia_gpu_process_memory_bytes{gpu="0",pid="200",name="train"} 1000
# HELP nvidia_gpu_process_sm_utilization_ratio SM utilization of the process over the last sample window.
# TYPE nvidia_gpu_process_sm_utilization_ratio gauge
nvidia_gpu_process_sm_utilization_ratio{gpu="0",pid="100",name="python3"} 0.6
nvidia_gpu_process_sm_utilization_ratio{gpu="0",pid="200",name="train"} 0.0
# HELP nvidia_gpu_process_lifetime_utilization_ratio Share of the process's lifetime in which a kernel was running.
# TYPE nvidia_gpu_process_lifetime_utilization_ratio gauge
nvidia_gpu_process_lifetime_utilization_ratio{gpu="0",pid="100",name="python3"} 0.4
nvidia_gpu_process_lifetime_utilization_ratio{gpu="0",pid="200",name="train"} 0.05
# HELP nvidia_gpu_process_peak_memory_bytes Most GPU memory the process has held.
# TYPE nvidia_gpu_process_peak_memory_bytes gauge
nvidia_gpu_process_peak_memory_bytes{gpu="0",pid="100",name="python3"} 3000
nvidia_gpu_process_peak_memory_bytes{gpu="0",pid="200",name="train"} 1500
# HELP nvidia_gpu_process_run_seconds Time since the process started using the GPU.
# TYPE nvidia_gpu_process_run_seconds gauge
nvidia_gpu_process_run_seconds{gpu="0",pid="100",name="python3"} 120.0
nvidia_gpu_process_run_seconds{gpu="0",pid="200",name="train"} 30.0
""",
        )
        self.assertEqual(fake.accounting_enabled, [(0, 1)])
        self.assertEqual(fake.since, NOW - 30_000_000)

    def test_no_process(self):
        fake = FakeNvml(
            gpus=[[], []],
            fail={"nvmlDeviceGetProcessUtilization": 6},
        )
        text = collect(fake)
        self.assert_well_formed(text)
        self.assertEqual(
            series(text, "nvidia_gpu_processes"),
            ['nvidia_gpu_processes{gpu="0"} 0', 'nvidia_gpu_processes{gpu="1"} 0'],
        )
        for metric in PER_PROCESS:
            self.assertNotIn(metric, text)
        self.assertEqual(series(text, "nvidia_gpu_process_collector_success")[0][-1], "1")

    def name_of(self, exe, comm="comm"):
        text = collect(FakeNvml(gpus=[[(1, 10)]]), {1: (exe, comm)})
        self.assert_well_formed(text)
        line = series(text, "nvidia_gpu_process_memory_bytes")[0]
        return re.search(r'name="([^"]*)"', line)[1]

    def test_name_is_the_executable_not_what_the_process_calls_itself(self):
        # a rewritten title changes argv[0] and comm, never the executable
        self.assertEqual(
            self.name_of("/usr/bin/python3.14", "ray::train(api_k"), "python3.14"
        )

    def test_deleted_executable(self):
        self.assertEqual(self.name_of("/tmp/build/train (deleted)"), "train")

    def test_comm_when_the_executable_cannot_be_read(self):
        self.assertEqual(self.name_of(None, "kworker/0:1"), "kworker_0_1")

    def test_process_that_is_gone(self):
        text = collect(FakeNvml(gpus=[[(1, 10)]]), {})
        self.assertIn('pid="1",name="unknown"} 10', text)

    def test_spaces_and_quotes(self):
        self.assertEqual(self.name_of('/opt/x/my "tool" v2'), "my__tool__v2")

    def test_long_name(self):
        self.assertEqual(self.name_of("/opt/" + "a" * 200), "a" * 64)

    def test_non_ascii_name(self):
        self.assertEqual(self.name_of("/home/u/학습.bin"), "__.bin")

    def test_name_that_is_not_utf8(self):
        self.assertEqual(self.name_of(b"/opt/run\xff"), "run_")
        self.assertEqual(self.name_of(None, b"run\xff\n2"), "run__2")

    def test_empty_name(self):
        self.assertEqual(self.name_of(None, ""), "unknown")

    def test_memory_not_available(self):
        text = collect(FakeNvml(gpus=[[(1, None)]], stats={1: stats(peak=None)}))
        self.assert_well_formed(text)
        self.assertNotIn("nvidia_gpu_process_memory_bytes", text)
        self.assertNotIn("nvidia_gpu_process_peak_memory_bytes", text)
        self.assertEqual(
            series(text, "nvidia_gpu_processes"), ['nvidia_gpu_processes{gpu="0"} 1']
        )

    def test_at_most_16_processes_largest_first(self):
        processes = [(pid, pid * 100) for pid in range(1, 21)] + [(99, None)]
        text = collect(FakeNvml(gpus=[processes]))
        self.assert_well_formed(text)
        lines = series(text, "nvidia_gpu_process_memory_bytes")
        self.assertEqual(
            [int(line.rsplit(" ", 1)[1]) for line in lines],
            [pid * 100 for pid in range(20, 4, -1)],
        )
        self.assertEqual(
            series(text, "nvidia_gpu_processes"), ['nvidia_gpu_processes{gpu="0"} 21']
        )

    def test_process_listed_twice_gives_one_series(self):
        text = collect(FakeNvml(gpus=[[(1, 10), (1, 20)]]))
        self.assert_well_formed(text)
        self.assertEqual(len(series(text, "nvidia_gpu_process_memory_bytes")), 1)

    def test_utilization_not_supported(self):
        text = collect(
            FakeNvml(
                gpus=[[(1, 10)]],
                stats={1: stats()},
                fail={"nvmlDeviceGetProcessUtilization": 3},
            )
        )
        self.assertNotIn("sm_utilization", text)
        self.assertIn("nvidia_gpu_process_memory_bytes{", text)
        self.assertIn("nvidia_gpu_process_run_seconds{", text)
        self.assertIn("collector_success 1", text)

    def test_a_process_without_a_sample_is_at_zero(self):
        # NOT_FOUND is NVML's "no sample"; the binding raises SUCCESS (0) instead
        for fail in ({}, {"nvmlDeviceGetProcessUtilization": 6},
                     {"nvmlDeviceGetProcessUtilization": 0}):
            with self.subTest(fail=fail):
                text = collect(FakeNvml(gpus=[[(1, 10)]], fail=fail))
                self.assertEqual(
                    series(text, "nvidia_gpu_process_sm_utilization_ratio"),
                    [
                        "nvidia_gpu_process_sm_utilization_ratio"
                        '{gpu="0",pid="1",name="python3"} 0.0'
                    ],
                )

    def test_a_sample_out_of_range_is_no_measurement(self):
        text = collect(FakeNvml(gpus=[[(1, 10)]], samples=[(1, NA_UINT)]))
        self.assertNotIn("sm_utilization", text)

    def test_graphics_contexts_are_listed(self):
        text = collect(
            FakeNvml(
                gpus=[[(1, 100), (2, None), (3, None)]],
                graphics=[[(1, 20), (2, 30), (3, None), (4, 500)]],
            )
        )
        self.assert_well_formed(text)
        self.assertEqual(
            series(text, "nvidia_gpu_processes"), ['nvidia_gpu_processes{gpu="0"} 4']
        )
        self.assertEqual(
            [
                (re.search(r'pid="(\d+)"', line)[1], line.rsplit(" ", 1)[1])
                for line in series(text, "nvidia_gpu_process_memory_bytes")
            ],
            # a process in both lists is counted once: the lists state a process's memory, not a context's
            [("4", "500"), ("1", "100"), ("2", "30")],
        )

    def test_graphics_not_supported(self):
        text = collect(
            FakeNvml(
                gpus=[[(1, 10)]],
                graphics=[[(2, 10)]],
                fail={"nvmlDeviceGetGraphicsRunningProcesses": 3},
            )
        )
        self.assertIn('nvidia_gpu_processes{gpu="0"} 1\n', text)
        self.assertNotIn('pid="2"', text)

    def test_accounting_field_the_binding_cannot_hold(self):
        text = collect(
            FakeNvml(gpus=[[(1, 10)]], stats={1: TypeError("NoneType")})
        )
        self.assertNotIn("run_seconds", text)
        self.assertIn("collector_success 1", text)

    def test_accounting_not_supported(self):
        for function in (
            "nvmlDeviceGetAccountingMode",
            "nvmlDeviceSetAccountingMode",
            "nvmlDeviceGetAccountingStats",
        ):
            with self.subTest(function=function):
                text = collect(
                    FakeNvml(
                        gpus=[[(1, 10)]], samples=[(1, 10)], fail={function: 3}
                    )
                )
                self.assertNotIn("lifetime", text)
                self.assertNotIn("peak_memory", text)
                self.assertNotIn("run_seconds", text)
                self.assertIn("nvidia_gpu_process_sm_utilization_ratio{", text)
                self.assertIn("collector_success 1", text)

    def test_lifetime_utilization_not_available(self):
        text = collect(
            FakeNvml(gpus=[[(1, 10)]], stats={1: stats(util=NA_UINT)})
        )
        self.assertNotIn("lifetime", text)
        self.assertIn("run_seconds", text)

    def test_stats_of_a_terminated_process_with_the_same_pid_are_ignored(self):
        text = collect(FakeNvml(gpus=[[(1, 10)]], stats={1: stats(running=0)}))
        self.assertNotIn("run_seconds", text)

    LISTS = (
        "nvmlDeviceGetComputeRunningProcesses",
        "nvmlDeviceGetGraphicsRunningProcesses",
        "nvmlDeviceGetProcessUtilization",
    )

    def test_a_process_that_appears_while_a_list_is_read(self):
        size = FakeNvml.NVML_ERROR_INSUFFICIENT_SIZE
        known = dict(gpus=[[(100, 2000)]], samples=[(100, 50)], stats={100: stats()})
        for function in self.LISTS:
            with self.subTest(function=function):
                text = collect(FakeNvml(**known, fail={function: [size]}))
                self.assertEqual(text, collect(FakeNvml(**known)))
                with self.assertRaises(NVMLError):
                    collect(FakeNvml(**known, fail={function: [size, size]}))

    def test_nvml_errors_propagate(self):
        for function in (
            "nvmlInit",
            "nvmlDeviceGetComputeRunningProcesses",
            "nvmlDeviceGetGraphicsRunningProcesses",
            "nvmlDeviceGetProcessUtilization",
            "nvmlDeviceGetAccountingStats",
        ):
            with self.subTest(function=function):
                fake = FakeNvml(gpus=[[(1, 10)]], fail={function: 999})
                with self.assertRaises(NVMLError):
                    collect(fake)


class WriteTest(unittest.TestCase):
    def test_replaced_atomically_and_world_readable(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gpu_processes.prom"
            path.write_text("old\n")
            inode = path.stat().st_ino
            collector.write(path, "new\n")
            self.assertEqual(path.read_text(), "new\n")
            self.assertNotEqual(path.stat().st_ino, inode)
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            self.assertEqual([p.name for p in Path(directory).iterdir()], [path.name])


GOOD = collector.render({collector.SUCCESS: [("", 1)]})


class FakeChild:
    """A collection child: exits with status, is too slow, or cannot be killed."""

    def __init__(self, status=0, out=GOOD.encode(), err=b"", slow=False, immortal=False):
        self.status, self.out, self.err = status, out, err
        self.slow = slow or immortal
        self.immortal = immortal
        self.returncode = None
        self.killed = False

    def communicate(self, timeout):
        if self.returncode is None:
            if self.immortal or (self.slow and not self.killed):
                raise subprocess.TimeoutExpired("child", timeout)
            self.returncode = -9 if self.killed else self.status
        return self.out, self.err

    def kill(self):
        self.killed = True

    def poll(self):
        if not self.immortal and self.returncode is None and self.killed:
            self.returncode = -9
        return self.returncode


class CollectorTest(unittest.TestCase):
    def collector(self, *children):
        self.started = []
        queue = list(children)

        def start():
            self.started.append(queue.pop(0))
            return self.started[-1]

        return collector.Collector(start, timeout=20, kill_wait=1)

    def test_in_time(self):
        self.assertEqual(self.collector(FakeChild()).collect(), (GOOD, None))

    def test_exit_non_zero_gives_the_last_line_of_its_errors(self):
        child = FakeChild(status=1, err=b"warning\nNVMLError(9)\n")
        self.assertEqual(self.collector(child).collect(), (None, "NVMLError(9)"))
        self.assertEqual(
            self.collector(FakeChild(status=-11, out=b"")).collect(),
            (None, "exit status -11"),
        )

    def test_output_that_is_not_a_complete_text(self):
        for out in (b"\xff\n", b"", GOOD.encode()[:-1], b"something else\n"):
            with self.subTest(out=out):
                text, problem = self.collector(FakeChild(out=out)).collect()
                self.assertIsNone(text)
                self.assertTrue(problem)

    def test_child_that_cannot_be_started(self):
        def start():
            raise OSError(12, "Cannot allocate memory")

        text, problem = collector.Collector(start).collect()
        self.assertIsNone(text)
        self.assertIn("Cannot allocate memory", problem)

    def test_too_slow_is_killed(self):
        slow = FakeChild(slow=True)
        subject = self.collector(slow, FakeChild())
        self.assertEqual(subject.collect(), (None, "no answer within 20 s"))
        self.assertTrue(slow.killed)
        self.assertEqual(subject.collect(), (GOOD, None))

    def test_no_second_child_while_an_unkillable_one_lives(self):
        stuck = FakeChild(immortal=True)
        subject = self.collector(stuck, FakeChild())
        for _ in range(3):
            self.assertEqual(subject.collect(), (None, "no answer within 20 s"))
        self.assertEqual(self.started, [stuck])
        stuck.immortal = False
        self.assertEqual(subject.collect(), (GOOD, None))
        self.assertEqual(len(self.started), 2)

    def test_a_real_child_that_hangs_is_killed(self):
        children = []

        def start():
            children.append(
                subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(60)"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
            )
            return children[-1]

        text, problem = collector.Collector(start, timeout=0.2).collect()
        self.assertIsNone(text)
        self.assertEqual(children[0].returncode, -9)

    def family(self, directory, escaped):
        """A start for a child that ends at once and leaves a descendant that holds its pipes."""
        descendant = (
            "import os, subprocess, sys; child = subprocess.Popen(['sleep', '60'], "
            f"start_new_session={escaped}); open(sys.argv[1], 'a').write(f'{{child.pid}}\\n')"
        )
        pids = Path(directory) / "pids"
        return pids, lambda: collector.Child([sys.executable, "-c", descendant, str(pids)])

    def ended(self, pid):
        for _ in range(100):
            try:
                if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    return True
            except (FileNotFoundError, ProcessLookupError):
                return True
            time.sleep(0.05)
        return False

    def test_a_descendant_that_holds_the_pipes_is_killed_with_the_child(self):
        with tempfile.TemporaryDirectory() as directory:
            pids, start = self.family(directory, escaped=False)
            subject = collector.Collector(start, timeout=1, kill_wait=5)
            for _ in range(2):
                self.assertEqual(subject.collect(), (None, "no answer within 1 s"))
                self.assertIsNone(subject.stuck)
            started = pids.read_text().split()
            self.assertEqual(len(started), 2)
            for pid in started:
                self.assertTrue(self.ended(pid))

    def test_a_descendant_out_of_reach_counts_as_stuck(self):
        with tempfile.TemporaryDirectory() as directory:
            pids, start = self.family(directory, escaped=True)
            subject = collector.Collector(start, timeout=1, kill_wait=0.2)
            try:
                for _ in range(3):
                    self.assertEqual(subject.collect(), (None, "no answer within 1 s"))
                (holder,) = pids.read_text().split()
            finally:
                for pid in pids.read_text().split():
                    os.kill(int(pid), signal.SIGKILL)
            self.assertTrue(self.ended(holder))
            subject.start = lambda: FakeChild()
            self.assertEqual(subject.collect(), (GOOD, None))

    def test_the_collection_has_a_session_of_its_own(self):
        child = collector.Child([sys.executable, "-c", "import os; print(os.getsid(0) == os.getpid())"])
        self.assertEqual(child.communicate(timeout=30)[0], b"True\n")

    def real_child(self, binding):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "pynvml.py").write_text(binding)
            with mock.patch.dict(
                os.environ,
                {"PYTHONPATH": directory, "PYTHONDONTWRITEBYTECODE": "1"},
            ):
                return collector.Collector().collect()

    def test_the_script_as_its_own_child(self):
        text, problem = self.real_child(
            "class NVMLError(Exception): pass\n"
            "def nvmlInit(): pass\n"
            "def nvmlShutdown(): pass\n"
            "def nvmlDeviceGetCount(): return 0\n"
        )
        self.assertEqual((text, problem), (GOOD, None))
        text, problem = self.real_child("def nvmlInit(): raise RuntimeError('no')\n")
        self.assertIsNone(text)
        self.assertIn("RuntimeError('no')", problem)


class LoopTest(unittest.TestCase):
    def run_loop(self, results, write=None, clock=None, argv=("/x/file.prom",), remove=None):
        """Runs the service for len(results) intervals; returns writes, journal, sleeps."""
        sleeps, journal = [], io.StringIO()
        results = list(results)
        count = len(results)
        times = iter(clock or [0.0] * count)

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) == count:
                raise KeyboardInterrupt

        with (
            mock.patch.object(
                collector.Collector, "collect", lambda _: results.pop(0)
            ),
            mock.patch.object(collector, "write", side_effect=write) as written,
            mock.patch.object(collector.time, "time", lambda: next(times)),
            mock.patch.object(collector.time, "sleep", sleep),
            mock.patch.object(collector.sys, "stderr", journal),
            mock.patch.object(collector.os, "remove", side_effect=remove) as self.removed,
        ):
            with self.assertRaises(KeyboardInterrupt):
                collector.main(list(argv))
        return written.call_args_list, journal.getvalue().splitlines(), sleeps

    def test_collects_at_every_interval_boundary(self):
        writes, journal, sleeps = self.run_loop(
            [(GOOD, None)] * 3, clock=[100.0, 125.0, 150.5]
        )
        self.assertEqual(writes, [mock.call("/x/file.prom", GOOD)] * 3)
        self.assertEqual(sleeps, [20.0, 25.0, 29.5])
        self.assertEqual(journal, [])

    def test_a_failure_is_written_every_time_and_logged_on_change(self):
        writes, journal, _ = self.run_loop(
            [(GOOD, None), (None, "a"), (None, "a"), (None, "b"), (GOOD, None),
             (GOOD, None), (None, "a")]
        )
        failed = writes[1].args[1]
        self.assertIn("nvidia_gpu_process_collector_success 0\n", failed)
        self.assertNotIn("{", failed)
        self.assertEqual([call.args[1] for call in writes][2:4], [failed] * 2)
        self.assertEqual(
            journal,
            [
                "GPU process collection failed: a",
                "GPU process collection failed: b",
                "GPU process collection works again",
                "GPU process collection failed: a",
            ],
        )

    def test_a_failed_write_is_logged_once_and_does_not_end_the_loop(self):
        errors = [OSError(28, "No space left", name) for name in ("a1", "a2")]
        writes, journal, _ = self.run_loop(
            [(GOOD, None)] * 3, write=[*errors, None], argv=()
        )
        self.assertEqual(writes, [mock.call(collector.OUTPUT, GOOD)] * 3)
        self.assertEqual(len(journal), 2)
        self.assertIn("No space left", journal[0])
        self.assertIn("works again", journal[1])
        self.assertEqual(self.removed.call_args_list, [mock.call(collector.OUTPUT)] * 2)

    def test_a_failed_write_leaves_no_old_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "gpu_processes.prom"
            path.write_text(GOOD)
            with mock.patch.object(collector.os, "replace", side_effect=OSError(28, "No space left")):
                self.run_loop([(GOOD, None)], write=collector.write, argv=(str(path),), remove=os.remove)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_an_old_file_that_cannot_be_removed_is_in_the_journal(self):
        full = OSError(28, "No space left")
        for remove, expected in (
            (OSError(30, "Read-only file system"), "the old file stays: OSError: Read-only file system"),
            (FileNotFoundError(2, "No such file"), None),
        ):
            with self.subTest(remove=remove):
                _, journal, _ = self.run_loop([(GOOD, None)] * 2, write=full, remove=remove)
                self.assertEqual(len(journal), 1)
                self.assertIn("No space left", journal[0])
                self.assertEqual("the old file stays" in journal[0], expected is not None)
                self.assertIn(expected or "", journal[0])


if __name__ == "__main__":
    unittest.main()
