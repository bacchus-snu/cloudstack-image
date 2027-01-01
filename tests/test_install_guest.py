import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from fakeroot import (
    DCGM_UNIT,
    DEFAULT_COUNTERS,
    NODE_UNIT,
    ZPROFILE_TEXT,
    packaged_files,
    put,
    snapshot,
)

ROOT = Path(__file__).resolve().parent.parent
GUEST = ROOT / "guest"
DISPLAY = "Ubuntu 26.04 LTS NVIDIA 620 (2027-01-01)"


def guest(name):
    return (GUEST / name).read_text()


# every file the image carries: path, mode, content
IMAGE_FILES = {
    "/usr/local/bin/gpu-present": (0o755, guest("gpu-present")),
    "/usr/local/bin/gpu-processes": (0o755, guest("gpu-processes")),
    "/usr/local/bin/snucse-banner": (0o755, guest("snucse-banner")),
    "/etc/systemd/system/gpu-processes.service": (0o644, guest("gpu-processes.service")),
    "/etc/systemd/system/vmagent.service": (0o644, guest("vmagent.service")),
    "/etc/vmagent/scrape.yml": (0o644, guest("scrape.yml")),
    "/etc/systemd/system/nvidia-dcgm.service.d/snucse-cloud.conf": (
        0o644,
        guest("nvidia-dcgm.conf"),
    ),
    "/etc/systemd/system/nvidia-dcgm-exporter.service.d/snucse-cloud.conf": (
        0o644,
        guest("nvidia-dcgm-exporter.conf"),
    ),
    "/etc/systemd/system/prometheus-node-exporter.service.d/snucse-cloud.conf": (
        0o644,
        guest("prometheus-node-exporter.conf"),
    ),
    "/etc/tmpfiles.d/snucse-cloud.conf": (0o644, guest("tmpfiles.conf")),
    "/etc/default/prometheus-node-exporter": (
        0o644,
        guest("prometheus-node-exporter.default"),
    ),
    "/etc/dcgm-exporter/counters.csv": (
        0o644,
        guest("notice") + DEFAULT_COUNTERS.replace("# DCGM_FI_PROF_SM_", "DCGM_FI_PROF_SM_"),
    ),
    "/etc/snucse-cloud/metrics-policy.txt": (0o644, guest("metrics-policy.txt")),
    "/etc/snucse-cloud/image": (0o644, DISPLAY + "\n"),
    "/etc/profile.d/snucse-banner.sh": (0o644, guest("snucse-banner.sh")),
    "/etc/claude-code/CLAUDE.md": (0o644, guest("metrics-policy.txt")),
    "/etc/ampcode/AGENTS.md": (0o644, guest("metrics-policy.txt")),
    "/etc/windsurf/rules/snucse-cloud.md": (
        0o644,
        "---\ntrigger: always_on\n---\n\n" + guest("metrics-policy.txt"),
    ),
}


class InstallerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.root = self.directory / "root"
        self.runs = 0
        packaged_files(self.root)

    def run_installer(self, action, *extra, stage=None):
        self.runs += 1
        self.stage = stage or self.directory / f"stage{self.runs}"
        return subprocess.run(
            ["bash", ROOT / "install-guest.sh", action, self.root, self.stage, DISPLAY, *extra],
            capture_output=True,
            text=True,
        )

    def written(self, before):
        after = snapshot(self.root)
        return {
            path: (value[0] & 0o7777, value[2].decode())
            for path, value in after.items()
            if value[2] is not None and value != before.get(path)
        }

    def test_the_image_carries_exactly_these_files(self):
        before = snapshot(self.root)
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = dict(IMAGE_FILES)
        expected["/etc/zsh/zprofile"] = (0o644, ZPROFILE_TEXT + guest("zprofile"))
        self.assertEqual(self.written(before), expected)
        directories = {p.stat().st_mode & 0o7777 for p in self.root.rglob("*") if p.is_dir()}
        self.assertEqual(directories, {0o755})

    def test_tells_what_it_installed_and_keeps_the_sources(self):
        lines = self.run_installer("install").stdout.splitlines()
        listed = {}
        for line in lines:
            mode, state, path = line.split(" ")
            listed[path] = (mode, state)
        self.assertEqual(len(lines), len(IMAGE_FILES) + 1)
        self.assertEqual(listed.pop("/etc/zsh/zprofile"), ("append", "absent"))
        self.assertEqual(listed.keys(), IMAGE_FILES.keys())
        for path, (mode, content) in IMAGE_FILES.items():
            with self.subTest(path=path):
                state = "other" if path == "/etc/default/prometheus-node-exporter" else "absent"
                self.assertEqual(listed[path], (f"{mode:o}", state))
                self.assertEqual((self.stage / path[1:]).read_text(), content)

    def test_compose_writes_nothing_into_the_root(self):
        before = snapshot(self.root)
        result = self.run_installer("compose")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(result.stdout, self.run_installer("install").stdout)

    def test_a_second_run_writes_nothing(self):
        self.run_installer("install")
        before = snapshot(self.root)
        result = self.run_installer("install")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual({line.split(" ")[1] for line in result.stdout.splitlines()}, {"same"})

    def test_a_wrong_mode_is_set_right(self):
        self.run_installer("install")
        (self.root / "usr/local/bin/gpu-present").chmod(0o777)
        result = self.run_installer("install")
        self.assertIn("755 other /usr/local/bin/gpu-present\n", result.stdout)
        self.assertEqual((self.root / "usr/local/bin/gpu-present").stat().st_mode & 0o7777, 0o755)

    def test_a_package_that_starts_its_unit_differently(self):
        for unit, line in (
            (DCGM_UNIT, "ExecStart=/usr/bin/dcgm-exporter -f /other.csv"),
            (NODE_UNIT, "ExecStart=/usr/bin/prometheus-node-exporter"),
        ):
            for action in ("compose", "install"):
                with self.subTest(unit=unit, action=action):
                    packaged_files(self.root)
                    put(self.root, unit, line + "\n")
                    before = snapshot(self.root)
                    result = self.run_installer(action)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"{unit}: expected ", result.stderr)
                    self.assertIn(line, result.stderr)
                    self.assertEqual(snapshot(self.root), before)

    def test_install_needs_both_units_and_compose_plans_without_one(self):
        (self.root / NODE_UNIT[1:]).unlink()
        self.assertNotEqual(self.run_installer("install").returncode, 0)
        result = self.run_installer("compose")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_counters_of_another_form(self):
        put(self.root, "/etc/dcgm-exporter/default-counters.csv", "# nothing\n")
        self.assertNotEqual(self.run_installer("install").returncode, 0)

    def test_the_zsh_profile(self):
        target = self.root / "etc/zsh/zprofile"
        put(self.root, "/etc/zsh/zprofile", "own line", 0o600)
        self.assertEqual(self.run_installer("install-live").returncode, 0)
        self.assertEqual(target.read_text(), "own line\n" + guest("zprofile"))
        self.assertEqual(target.stat().st_mode & 0o7777, 0o600)
        target.unlink()
        self.assertNotEqual(self.run_installer("install").returncode, 0)
        result = self.run_installer("install-live")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("zprofile", result.stdout)
        self.assertFalse(target.exists())

    def test_files_of_the_caller(self):
        stage = self.directory / "stage"
        put(stage, "/usr/local/lib/x", "text\n")
        result = self.run_installer("install", "755", "/usr/local/lib/x", stage=stage)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("755 absent /usr/local/lib/x\n", result.stdout)
        self.assertEqual((self.root / "usr/local/lib/x").stat().st_mode & 0o7777, 0o755)


class BuildTest(unittest.TestCase):
    BUILD = (ROOT / "build_image.sh").read_text()

    def test_the_build_leaves_the_list_to_the_installer(self):
        self.assertEqual(len(re.findall(r"install-guest\.sh", self.BUILD)), 1)
        for path in IMAGE_FILES:
            self.assertNotIn(path, self.BUILD)
        for path in GUEST.iterdir():
            if path.name != "zprofile":
                self.assertNotIn(f"$GUEST_DIR/{path.name}", self.BUILD)

    def test_the_build_compares_every_installed_file_on_the_finished_disk(self):
        """Runs the build's own lines over an installed root, then over one with a damaged file."""
        record = re.search(
            r'^"\$SCRIPT_DIR/install-guest\.sh".*?^done <installed$', self.BUILD, re.M | re.S
        ).group()
        check = re.search(
            r"^for \(\(i = 0; i < \$\{#INSTALLED\[@\]\}.*?^tail -n 1 .*?$", self.BUILD, re.M | re.S
        ).group()
        for damaged in (None, *IMAGE_FILES, "/etc/zsh/zprofile"):
            with self.subTest(damaged=damaged), tempfile.TemporaryDirectory() as directory:
                packaged_files(Path(directory) / "root")
                script = (
                    f"set -euo pipefail\ncd {directory}\nSCRIPT_DIR={ROOT} GUEST_DIR={GUEST}\n"
                    f"WORK_DIR={directory} ROOT_DIR={directory}/root IMAGE_DISPLAY='{DISPLAY}'\n"
                    f"{record}\n"
                    + (f": >{directory}/root{damaged}\n" if damaged else "")
                    + check
                )
                result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
                self.assertEqual(result.returncode != 0, damaged is not None, result.stderr)


if __name__ == "__main__":
    unittest.main()
