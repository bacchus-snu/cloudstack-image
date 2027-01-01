import os
import re
import subprocess
import tempfile
import unittest
from fnmatch import fnmatchcase
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = (ROOT / ".github/workflows/images.yaml").read_text()
CHECKS = (ROOT / ".github/workflows/checks.yaml").read_text()
DEPLOY = (ROOT / "deploy.sh").read_text()
BUILD = (ROOT / "build_image.sh").read_text()


class PublishingTest(unittest.TestCase):
    def test_rebuilt_on_the_first_of_each_month_in_korea(self):
        (cron,) = re.findall(r"cron: '([^']+)'", WORKFLOW)
        minute, hour, day, month, weekday = cron.split()
        self.assertEqual((day, month, weekday), ("1", "*", "*"))
        # the image's date is the KST day of the run: 00:00-14:59 UTC is the same day in Korea
        self.assertLess(int(hour), 15)
        self.assertNotEqual(int(minute), 0)

    def test_a_pull_request_publishes_nothing(self):
        conditions = [line for line in WORKFLOW.splitlines() if "refs/heads/main" in line]
        self.assertEqual(len(conditions), 3)
        for line in conditions:
            with self.subTest(line=line.strip()):
                self.assertIn("github.event_name != 'pull_request'", line)


def trigger(workflow, event):
    """The lines under an event of the workflow's "on:"."""
    events = workflow.split("\non:\n", 1)[1].split("\n\n", 1)[0] + "\n"
    return re.search(rf"^  {event}:\n((?:    .*\n)*)", events, re.M).group(1)


class TriggerTest(unittest.TestCase):
    def paths(self, event):
        return re.findall(r"^      - (\S+)$", trigger(WORKFLOW, event).split("paths:\n")[1], re.M)

    def builds(self, event, *changed):
        # "*" of fnmatch crosses directories, as "**" does in a workflow
        return any(fnmatchcase(path, pattern) for path in changed for pattern in self.paths(event))

    def files(self, directory):
        return [
            str(path.relative_to(ROOT))
            for path in (ROOT / directory).rglob("*")
            if path.is_file() and "__pycache__" not in path.parts
        ]

    def test_a_change_to_what_an_image_is_made_of_builds(self):
        made_of = [
            "build_image.sh", "deploy.sh", "install-guest.sh", "dcgm-counters.sh", "driver-version.sh", "publish.py",
            ".github/workflows/images.yaml", *self.files("guest"),
        ]
        for event in ("push", "pull_request"):
            for path in made_of:
                with self.subTest(event=event, path=path):
                    self.assertTrue((ROOT / path).exists())
                    self.assertTrue(self.builds(event, path))

    def test_a_change_to_tests_or_the_retrofit_builds_and_publishes_nothing(self):
        others = [*self.files("tests"), *self.files("retrofit"), ".github/workflows/checks.yaml"]
        self.assertGreater(len(others), 10)
        for event in ("push", "pull_request"):
            for path in others:
                with self.subTest(event=event, path=path):
                    self.assertFalse(self.builds(event, path))

    def test_the_checks_run_on_every_change(self):
        for event in ("push", "pull_request", "workflow_call"):
            self.assertEqual(trigger(CHECKS, event), "")
        self.assertIn("python3 -m unittest discover tests", CHECKS)
        self.assertNotIn("secrets.", CHECKS)

    def test_no_image_is_built_when_the_checks_fail(self):
        self.assertIn("  checks:\n    if: ${{ !inputs.cleanup_only }}\n    uses: ./.github/workflows/checks.yaml\n", WORKFLOW)
        self.assertRegex(WORKFLOW, r"  build:\n    needs: \[version, checks\]\n")

    def test_every_script_is_checked(self):
        for path in (*ROOT.glob("*.sh"), *(ROOT / "retrofit").glob("*.sh")):
            name = str(path.relative_to(ROOT))
            self.assertIn(name, re.search(r"shellcheck .*?\n(?= *python3)", CHECKS, re.S).group(), name)


class DriverVersionTest(unittest.TestCase):
    def test_each_profile_names_its_driver_branch_and_no_other_version(self):
        self.assertEqual(
            re.findall(r"^  nvidia-(\d+)\)\n    DRIVER=(\d+)$", DEPLOY, re.M),
            [("620", "620"), ("580", "580")],
        )
        self.assertNotIn("DRIVER_VERSION", DEPLOY)

    def check(self, *versions):
        return subprocess.run(
            ["sh", ROOT / "driver-version.sh", *versions], capture_output=True, text=True
        )

    def test_one_version_of_the_branch_everywhere(self):
        result = self.check("620", "620.70.10", "620.70.10", "620.70.10")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_user_space_of_another_branch(self):
        for version in ("630.12.4", "6200.1.2", "62.0.1", ""):
            with self.subTest(version=version):
                result = self.check("620", version, version)
                self.assertEqual(result.returncode, 1)
                self.assertIn("620", result.stderr)

    def test_a_kernel_module_of_another_version(self):
        result = self.check("620", "620.70.10", "620.70.10", "620.65.2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("620.65.2", result.stderr)
        self.assertIn("620.70.10", result.stderr)

    def test_no_kernel_module(self):
        result = self.check("620", "620.70.10")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no NVIDIA module", result.stderr)

    def build_check(self, modules, user_space="580.196.11"):
        """Runs the build's own lines, from the kernel it boots to the comparison, over a root whose
        kernels resolve the name nvidia to the given versions (kernel -> version)."""
        lines = re.search(r'^BOOT_KERNEL=.*?^"\$SCRIPT_DIR/driver-version\.sh".*?$', BUILD, re.M | re.S).group()
        with tempfile.TemporaryDirectory() as directory:
            root, fakes = Path(directory) / "root", Path(directory) / "bin"
            (root / "boot/grub").mkdir(parents=True)
            fakes.mkdir()
            (root / "boot/grub/grub.cfg").write_text(
                "\tlinux\t/boot/vmlinuz-7.0.0-56-generic root=LABEL=x ro\n"
                "\tlinux\t/boot/vmlinuz-7.0.0-48-generic root=LABEL=x ro\n"
            )
            (Path(directory) / "driver-version").write_text(f"{user_space}\n")
            (fakes / "chroot").write_text('#!/bin/sh\nshift\nexec "$@"\n')
            known = "".join(f'  "{kernel} nvidia") echo {version} ;;\n' for kernel, version in modules.items())
            (fakes / "modinfo").write_text(
                '#!/bin/sh\n[ "$1" = -k ] && [ "$3 $4" = "-F version" ] || { echo "modinfo: unexpected $*" >&2; exit 2; }\n'
                f'case "$2 $5" in\n{known}  *) echo "modinfo: ERROR: Module $5 not found." >&2; exit 1 ;;\nesac\n'
            )
            for fake in fakes.iterdir():
                fake.chmod(0o755)
            script = f"set -euo pipefail\ncd {directory}\nSCRIPT_DIR={ROOT} ROOT_DIR={root} DRIVER=580\n{lines}\n"
            return subprocess.run(
                ["bash", "-c", script], capture_output=True, text=True,
                env={**os.environ, "PATH": f"{fakes}:{os.environ['PATH']}"},
            )

    def test_the_build_compares_the_module_of_the_kernel_it_boots(self):
        result = self.build_check({"7.0.0-56-generic": "580.196.11", "7.0.0-48-generic": "580.126.09"})
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_the_build_fails_on_a_module_of_another_version_in_the_kernel_it_boots(self):
        result = self.build_check({"7.0.0-56-generic": "580.126.09", "7.0.0-48-generic": "580.196.11"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("580.126.09", result.stderr)

    def test_the_build_fails_when_the_kernel_it_boots_has_no_module(self):
        result = self.build_check({"7.0.0-48-generic": "580.196.11"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("no NVIDIA module", result.stderr)


if __name__ == "__main__":
    unittest.main()
