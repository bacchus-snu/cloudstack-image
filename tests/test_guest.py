import os
import pty
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUEST = ROOT / "guest"
NOTICE = (GUEST / "notice").read_text() if (GUEST / "notice").exists() else None


class GpuPresentTest(unittest.TestCase):
    def status(self, *devices):
        with tempfile.TemporaryDirectory() as directory:
            for number, (vendor, device_class) in enumerate(devices):
                device = Path(directory) / f"0000:00:0{number}.0"
                device.mkdir()
                (device / "vendor").write_text(vendor + "\n")
                (device / "class").write_text(device_class + "\n")
            return subprocess.run(
                ["sh", GUEST / "gpu-present", directory], capture_output=True
            ).returncode

    def test_nvidia_display_device(self):
        for device_class in ("0x030200", "0x030000"):
            self.assertEqual(
                self.status(("0x1af4", "0x010000"), ("0x10de", device_class)), 0
            )

    def test_no_gpu(self):
        self.assertEqual(self.status(), 1)
        self.assertEqual(
            self.status(("0x1234", "0x030000"), ("0x10de", "0x068000")), 1
        )


class CountersTest(unittest.TestCase):
    DEFAULT = (
        "# Format,,\n"
        "DCGM_FI_PROF_DRAM_ACTIVE, gauge, x\n"
        "# DCGM_FI_PROF_SM_ACTIVE,          gauge, a\n"
        "# DCGM_FI_PROF_SM_OCCUPANCY,       gauge, b\n"
        "# DCGM_FI_PROF_PIPE_FP64_ACTIVE,   gauge, c\n"
    )

    def run_on(self, text):
        with tempfile.NamedTemporaryFile("w") as stream:
            stream.write(text)
            stream.flush()
            return subprocess.run(
                ["sh", ROOT / "dcgm-counters.sh", stream.name],
                capture_output=True,
                text=True,
            )

    def test_uncomments_exactly_the_two_fields(self):
        result = self.run_on(self.DEFAULT)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            self.DEFAULT.replace("# DCGM_FI_PROF_SM_", "DCGM_FI_PROF_SM_"),
        )

    def test_fails_when_a_field_is_missing_or_already_enabled(self):
        for text in (
            self.DEFAULT.replace("# DCGM_FI_PROF_SM_OCCUPANCY", "# OTHER"),
            self.DEFAULT.replace("# DCGM_FI_PROF_SM_ACTIVE", "DCGM_FI_PROF_SM_ACTIVE"),
            self.DEFAULT.rstrip("\n"),
        ):
            with self.subTest(text=text):
                self.assertNotEqual(self.run_on(text).returncode, 0)


class LoginNoticeTest(unittest.TestCase):
    def shown(self, shell, env=None, hushlogin=False, flags=("-i",)):
        """What the hook runs when a shell on a terminal sources it."""
        with tempfile.TemporaryDirectory() as home:
            if hushlogin:
                (Path(home) / ".hushlogin").touch()
            hook = Path(home) / "hook.sh"
            hook.write_text(
                (GUEST / "snucse-banner.sh")
                .read_text()
                .replace("/usr/local/bin/snucse-banner", "echo banner")
            )
            master, slave = pty.openpty()
            try:
                subprocess.run(
                    [shell, *flags, "-c", f". {hook}; echo end"],
                    env={"PATH": os.environ["PATH"], "HOME": home, **(env or {})},
                    stdin=subprocess.DEVNULL,
                    stdout=slave,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    timeout=30,
                    check=True,
                )
                output = os.read(master, 4096).decode()
            finally:
                os.close(master)
                os.close(slave)
        return [line for line in output.split("\r\n") if line.startswith("banner")]

    def test_shells(self):
        for name, flags in (
            ("sh", ("-i",)),
            ("bash", ("--norc", "-i")),
            ("zsh", ("-f", "-i")),
        ):
            shell = shutil.which(name)
            if shell is None:
                continue
            with self.subTest(shell=name):
                self.assertEqual(self.shown(shell, flags=flags), ["banner"])
                self.assertEqual(
                    self.shown(shell, {"SNUCSE_BANNER": "static"}, flags=flags),
                    ["banner --static"],
                )
                for env in ({"SNUCSE_BANNER": "off"}, {"TMUX": "x"}, {"STY": "x"}):
                    self.assertEqual(self.shown(shell, env, flags=flags), [])
                self.assertEqual(self.shown(shell, hushlogin=True, flags=flags), [])
                self.assertEqual(self.shown(shell, flags=flags[:-1]), [])


class NoticeTest(unittest.TestCase):
    def test_every_collection_file_starts_with_the_notice(self):
        files = sorted(
            path
            for path in GUEST.iterdir()
            if path.name not in ("notice", "metrics-policy.txt", "snucse-banner")
            and path.is_file()
        )
        self.assertGreater(len(files), 8)
        for path in files:
            with self.subTest(path=path.name):
                text = path.read_text()
                if text.startswith("#!"):
                    text = text.split("\n", 1)[1]
                self.assertTrue(text.startswith(NOTICE))

    def test_units_point_to_the_policy(self):
        units = [
            path
            for path in GUEST.iterdir()
            if path.suffix in (".service", ".timer", ".conf")
            and "[Unit]" in path.read_text()
        ]
        self.assertEqual(len(units), 5)
        for path in units:
            with self.subTest(path=path.name):
                self.assertIn(
                    "Documentation=file:/etc/snucse-cloud/metrics-policy.txt\n",
                    path.read_text(),
                )


class CollectorUnitTest(unittest.TestCase):
    def test_one_service_that_is_skipped_once_without_a_gpu(self):
        # a timer would start, and log a skipped start, every interval on an instance without a GPU
        self.assertFalse((GUEST / "gpu-processes.timer").exists())
        unit = (GUEST / "gpu-processes.service").read_text()
        for line in (
            "ExecCondition=/usr/local/bin/gpu-present",
            "ExecStart=/usr/local/bin/gpu-processes",
            "Restart=always",
            "ExecStopPost=/usr/bin/rm -f /run/prometheus-node-exporter/gpu_processes.prom",
            "WantedBy=multi-user.target",
        ):
            self.assertIn(line + "\n", unit)
        self.assertNotIn("Type=oneshot", unit)


class VmagentUnitTest(unittest.TestCase):
    def test_a_target_that_is_not_there_is_not_logged(self):
        unit = (GUEST / "vmagent.service").read_text()
        (command,) = [l for l in unit.splitlines() if l.startswith("ExecStart=")]
        self.assertIn(" -promscrape.suppressScrapeErrors ", command)

    def test_what_the_receiver_cannot_take_is_dropped_and_not_queued(self):
        unit = (GUEST / "vmagent.service").read_text()
        (command,) = [l for l in unit.splitlines() if l.startswith("ExecStart=")]
        flags = [word for word in command.split() if word.startswith("-remoteWrite.")]
        self.assertEqual(flags, [
            # without it vmagent takes a directory below the one it is started in, where it cannot write
            "-remoteWrite.tmpDataPath=/var/lib/vmagent",
            "-remoteWrite.disableOnDiskQueue",
            "-remoteWrite.dropSamplesOnOverload",
            # the queue in memory holds 100 blocks for each; the default is two for each CPU
            "-remoteWrite.queues=1",
        ])


if __name__ == "__main__":
    unittest.main()
