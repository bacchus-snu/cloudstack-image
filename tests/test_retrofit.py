import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fakeroot import NODE_UNIT, NODE_UNIT_TEXT, ZPROFILE_TEXT, packaged_files, put, snapshot
from test_install_guest import DISPLAY, GUEST, IMAGE_FILES, ROOT, guest

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("make", ROOT / "retrofit/make.py")
make = importlib.util.module_from_spec(spec)
spec.loader.exec_module(make)

URL = "https://metrics.example/api/v1/write"
IDENTITY = "cloudstack-image 0123, made then"
# a stand-in with what the shell quoting must keep: quotes, a backslash, a dollar sign, text beyond ASCII
FRAGMENT = (
    "(\n[ -n \"${INSTANCE_ID:-}\" ] || exit 0\n"
    "printf '%s \\055 $x\\n' \"$INSTANCE_ID\" > /var/lib/cloud/seen # 지표\n)\n"
)
EXPORTER = "prometheus-node-exporter"
NODE_DEFAULTS = f"/etc/default/{EXPORTER}"
SETTINGS = "/etc/default/vmagent"
TOKEN_STEP = "/usr/local/lib/snucse-cloud/metrics-token"
TOKEN_UNIT = "/etc/systemd/system/snucse-metrics-token.service"
STATE = "/etc/snucse-cloud/retrofit"
VMAGENT_UNIT = "/etc/systemd/system/vmagent.service"
OLD_UNIT = (ROOT / "retrofit/old/vmagent.service").read_text()
OLD_SCRAPE = (ROOT / "retrofit/old/scrape.yml").read_text()
OLD_SETTINGS = f'VMAGENT_ARGS="-remoteWrite.url={URL} -remoteWrite.label=instance_id=1-2"\n'
TOKEN_SETTINGS = guest("notice") + (
    f'VMAGENT_ARGS="-remoteWrite.url={URL} -remoteWrite.bearerTokenFile=/etc/vmagent/remote-write-token"\n'
)
COMMANDS = (
    "apt-get", "deb-systemd-helper", "df", "dpkg", "dpkg-deb", "dpkg-query", "getent", "journalctl", "nvidia-smi",
    "sleep", "ss", "sync", "systemctl", "systemd-tmpfiles", "update-rc.d",
)
# the only programs of this machine that the script finds
TOOLS = (
    "awk", "basename", "bash", "cat", "chmod", "chown", "cmp", "cp", "cut", "date", "diff", "dirname", "find", "flock", "grep",
    "head", "id", "install", "md5sum", "mkdir", "mktemp", "python3", "readlink", "rm", "rmdir", "sed", "sh", "sha256sum", "sort",
    "stat", "tail", "tar", "timeout", "touch", "tr",
)
LOCKS = (
    "/var/lib/dpkg/lock-frontend",
    "/var/lib/dpkg/lock",
    "/var/lib/apt/lists/lock",
    "/var/cache/apt/archives/lock",
    "/run/unattended-upgrades.lock",
)
RESTARTS = [EXPORTER, "nvidia-dcgm-exporter", "gpu-processes", "vmagent"]
READING = {"is-enabled", "is-active", "show"}
DONE, CHANGES, REFUSED, STOPPED, WRONG_USE, NOT_WHOLE = 0, 3, 10, 11, 12, 13
# as nvidia-smi -q -x of driver 620 writes it, shortened to what has processes
PROCESS = """\
\t\t\t<process_info>
\t\t\t\t<gpu_instance_id>N/A</gpu_instance_id>
\t\t\t\t<compute_instance_id>N/A</compute_instance_id>
\t\t\t\t<pid>{}</pid>
\t\t\t\t<type>{}</type>
\t\t\t\t<process_name>/usr/bin/python3</process_name>
\t\t\t\t<used_memory>512 MiB</used_memory>
\t\t\t</process_info>
"""
ACCOUNTED = """\
\t\t\t<accounted_process_info>
\t\t\t\t<pid>{}</pid>
\t\t\t\t<gpu_util>97 %</gpu_util>
\t\t\t\t<memory_util>41 %</memory_util>
\t\t\t\t<max_memory_usage>30210 MiB</max_memory_usage>
\t\t\t\t<time>86400000 ms</time>
\t\t\t\t<is_running>0</is_running>
\t\t\t</accounted_process_info>
"""


def smi(*gpus):
    """The answer for cards with (running processes, accounted processes)."""
    return (
        '<?xml version="1.0" ?>\n<!DOCTYPE nvidia_smi_log SYSTEM "nvsmi_device_v12.dtd">\n<nvidia_smi_log>\n'
        "\t<driver_version>620.70.10</driver_version>\n\t<attached_gpus>1</attached_gpus>\n"
        + "".join(
            f'\t<gpu id="0000000{number}:00:05.0">\n\t\t<product_name>NVIDIA A100-SXM4-40GB</product_name>\n'
            f"\t\t<processes>\n{running}\t\t</processes>\n"
            f"\t\t<accounted_processes>\n{accounted}\t\t</accounted_processes>\n"
            "\t\t<capabilities>\n\t\t</capabilities>\n\t</gpu>\n"
            for number, (running, accounted) in enumerate(gpus)
        )
        + "</nvidia_smi_log>\n"
    )


IDLE_GPU = smi(("", ""))
# made by the packages' scripts
TRACES = (
    "/etc/systemd/system/multi-user.target.wants/prometheus-node-exporter.service",
    "/etc/rc3.d/S01prometheus-node-exporter",
    "/var/lib/systemd/deb-systemd-helper-enabled/prometheus-node-exporter.service.dsh-also",
    "/usr/lib/python3/dist-packages/__pycache__/pynvml.cpython-314.pyc",
)
PACKAGE_FILES = {
    EXPORTER: {
        NODE_UNIT: NODE_UNIT_TEXT,
        NODE_DEFAULTS: 'ARGS=""\n',
        "/usr/bin/prometheus-node-exporter": "program\n",
    },
    "python3-pynvml": {"/usr/lib/python3/dist-packages/pynvml.py": "module\n"},
}


class InstanceTest(unittest.TestCase):
    """An instance made from the older image: a root directory and stand-ins for the programs."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "root"
        self.bin = Path(directory.name) / "bin"
        self.bin.mkdir()
        self.script_file = Path(directory.name) / "retrofit"
        self.killed = False
        for name in TOOLS:
            (self.bin / name).symlink_to(shutil.which(name))
        for name in COMMANDS:
            self.stand_in(name)
        # fails at the target that the file mv-fails names
        put(self.bin, "mv", f'#!/bin/sh\nfor target; do :; done\n[ "$target" != "$(cat {self.bin}/mv-fails 2>&1)" ] || {{ echo "mv: refused" >&2; exit 1; }}\n'
            'exec /usr/bin/mv "$@"\n', 0o755)
        packaged_files(self.root, node=False)
        put(self.root, "/usr/local/bin/vmagent", "binary\n", 0o755)
        put(self.root, "/etc/passwd", "root:x:0:0::/root:/bin/sh\nvmagent:x:999:999::/:/x\n")
        put(self.root, "/etc/group", "root:x:0:\n")
        put(self.root, VMAGENT_UNIT, OLD_UNIT)
        put(self.root, "/etc/vmagent/scrape.yml", OLD_SCRAPE)
        put(self.root, SETTINGS, OLD_SETTINGS)
        put(self.root, "/var/lib/cloud/data/instance-id", "1-2\n")
        put(self.root, "/home/ubuntu/.zprofile", "own\n")
        put(self.root, "/sys/bus/pci/devices/0/vendor", "0x10de\n")
        put(self.root, "/sys/bus/pci/devices/0/class", "0x030200\n")
        put(self.root, "/proc/1/comm", "systemd\n")
        put(self.root, "/proc/uptime", "1000.00 1.00\n")
        for path in LOCKS[:4]:
            put(self.root, path, "", 0o640)
        for path in ("var/lib/dpkg/updates", "var/lib/dpkg/info", "run", "var/tmp", "usr/bin"):
            (self.root / path).mkdir(parents=True, exist_ok=True)
        (self.root / "usr/bin/python3").symlink_to("python3.14")
        running = ("nvidia-dcgm.service", "nvidia-dcgm-exporter.service", "vmagent.service")
        self.set(
            root=str(self.root),
            clock=1000,
            calls=[],
            packages={"datacenter-gpu-manager-exporter": "installed"},
            versions={"python3-minimal": "3.14.3-0ubuntu2"},
            package_files=PACKAGE_FILES,
            enabled={unit: "enabled" for unit in running},
            units={unit: {"skipped": False, "started": 0, "fails_after": None} for unit in running},
            audit="",
            verify="",
            origin="Ubuntu:26.04/resolute",
            apt_also=[],
            network=True,
            downloads=True,
            updated=False,
            appears=None,
            directories=[],
            hooks=[],
            loaded=[],
            apt_fails=False,
            postinst={},
            prerm_fails=[],
            triggers=None,
            trigger_fails=False,
            prerm_words="old {} package prerm maintainer script subprocess failed with exit status 1",
            stays=[],
            dpkg_busy=0,
            enable_fails=[],
            breaks={},
            skipped=[],
            token_step={},
            token_step_fails=False,
            exporter_starts=[],
            listening="",
            free={},
            answers={"nvidia-smi": [0, IDLE_GPU], "journalctl": [0, "its last line\n"]},
            signals=[],
        )
        self.script = self.render()

    def render(self, fragment=FRAGMENT):
        return make.render(fragment, URL, IDENTITY, root=self.root, path=self.bin)

    def stand_in(self, name):
        put(self.bin, name, f"#!{sys.executable} -IS\n" + (ROOT / "tests/fake_commands.py").read_text(), 0o755)

    def tearDown(self):
        """However a test ends, the node exporter has never started with other settings than the image's, no package is
        half installed, and nothing is left in the directory for temporary files."""
        for read in self.get("exporter_starts"):
            self.assertEqual(
                read, [guest("prometheus-node-exporter.default"), guest("prometheus-node-exporter.conf"), True])
        if not self.killed:
            self.assertEqual(list((self.root / "var/tmp").iterdir()), [])

    def set(self, **values):
        path = self.bin / "state.json"
        state = json.loads(path.read_text()) if path.exists() else {}
        path.write_text(json.dumps({**state, **values}))

    def get(self, name):
        return json.loads((self.bin / "state.json").read_text()).get(name)

    def active(self, unit):
        """Whether the unit runs now and will in an hour."""
        found = self.get("units").get(f"{unit}.service")
        return bool(found) and not found["skipped"] and found["fails_after"] is None

    def run_script(self, *arguments, script=None):
        self.set(calls=[], updated=False)
        self.script_file.write_text(script or self.script)
        result = subprocess.run(
            ["bash", self.script_file, *arguments], input="for nobody\n", capture_output=True, text=True)
        self.assertFalse(self.get("stdin_was_read"))
        if result.returncode != WRONG_USE:
            self.assertEqual(result.stderr, "")  # the script's own lines are all there is on the session
        self.assertNotRegex(result.stdout, r": line \d+: ")  # bash's own complaints
        if result.returncode != STOPPED:
            self.assertNotIn("programs said", result.stdout)
        return result

    def apply(self, display=DISPLAY, **options):
        return self.run_script("apply", display, **options)

    def assert_applies(self, *arguments, **options):
        result = self.apply(*arguments, **options)
        self.assertEqual(result.returncode, DONE, result.stdout + result.stderr)
        return result

    def text(self, path):
        return (self.root / path[1:]).read_text()

    def there(self, path):
        return (self.root / path[1:]).exists()

    def record(self):
        return self.text(f"{STATE}/record")

    def systemctl(self, *verbs):
        """The units given to systemctl with one of these verbs, in order, without the token step's."""
        return [
            call[-1].removesuffix(".service")
            for call in self.get("calls")
            if call[0] == "systemctl" and call[1] in verbs and call[2:] != ["snucse-metrics-token.service"]
        ]

    def snapshot(self):
        found = snapshot(self.root)
        del found["/var/tmp"]  # its time, as the work directory comes and goes
        # the kernel's
        return {path: value for path, value in found.items() if path != "/proc" and not path.startswith("/proc/")}

    def assert_refused(self, *reasons):
        """check and apply both name the reasons, and neither changes anything."""
        before, state = self.snapshot(), self.changeable_state()
        for arguments in (("check", DISPLAY), ("apply", DISPLAY)):
            with self.subTest(arguments=arguments):
                result = self.run_script(*arguments)
                self.assertEqual(result.returncode, REFUSED, result.stdout + result.stderr)
                for reason in reasons:
                    self.assertIn(reason, result.stdout)
                self.assert_read_only()
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(self.changeable_state(), state)
        self.assertTrue(result.stdout.endswith("apply: refused, nothing was changed\n"), result.stdout)

    def changeable_state(self):
        return [self.get(name) for name in ("packages", "enabled", "units")]

    def assert_read_only(self):
        for call in self.get("calls"):
            if call[0] == "systemctl":
                self.assertIn(call[1], READING)
            elif call[0] == "apt-get":
                self.assertTrue({"-s", "update", "--download-only"} & set(call), call)
                self.assertTrue(call[call.index("-c") + 1].endswith("/private.conf"))
                self.assertIn("Debug::NoLocking=true", call)
            elif call[0] == "dpkg":
                self.assertIn(call[1], ("--audit", "--verify"))
            else:
                self.assertNotIn(call[0], ("sync", "systemd-tmpfiles", "sleep"))


class CheckTest(InstanceTest):
    def test_an_old_instance(self):
        before, state = self.snapshot(), self.changeable_state()
        result = self.run_script("check")
        self.assertEqual(result.returncode, CHANGES, result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.changeable_state(), state)
        self.assert_read_only()
        lines = result.stdout.splitlines()
        expected = {"package  install prometheus-node-exporter", "package  install python3-pynvml"}
        replaced = (VMAGENT_UNIT, "/etc/vmagent/scrape.yml")
        for path in (*IMAGE_FILES, TOKEN_STEP, TOKEN_UNIT):
            expected.add(f"file     {'replace' if path in replaced else 'create'} {path}")
        expected.add("line     add to /etc/zsh/zprofile")
        expected.update(f"service  restart {name}" for name in RESTARTS)
        for name in (EXPORTER, "gpu-processes", "snucse-metrics-token"):
            expected.add(f"service  enable {name}")
        self.assertEqual(lines[0], f"check: script {IDENTITY}")
        self.assertEqual(set(lines[1:-1]), expected)
        self.assertEqual(lines[-1], "check: apply would make these changes")

    def test_usage(self):
        before = self.snapshot()
        for arguments in ((), ("apply",), ("apply", ""), ("apply", "a", "b"), ("apply", "a\nb"), ("other",)):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_script(*arguments).returncode, WRONG_USE)
                self.assertEqual(self.get("calls"), [])
        self.assertEqual(self.snapshot(), before)


class ApplyTest(InstanceTest):
    def test_brings_an_old_instance_to_the_image_and_touches_nothing_else(self):
        before = self.snapshot()
        self.assert_applies()
        after = self.snapshot()
        written = {
            path: (value[0] & 0o7777, value[2].decode())
            for path, value in after.items()
            if value[2] is not None and value != before.get(path) and path not in TRACES
            and not path.startswith(("/var/lib/dpkg/info/", "/var/log/apt/"))
        }
        for name in ("record", "files"):
            written.pop(f"{STATE}/{name}")
        expected = dict(IMAGE_FILES)
        expected["/etc/zsh/zprofile"] = (0o644, ZPROFILE_TEXT + guest("zprofile"))
        for files in PACKAGE_FILES.values():
            expected.update({path: (0o644, text) for path, text in files.items() if path != NODE_DEFAULTS})
        expected[TOKEN_STEP] = (0o755, (ROOT / "retrofit/metrics-token").read_text() + FRAGMENT)
        expected[TOKEN_UNIT] = (0o644, (ROOT / "retrofit/snucse-metrics-token.service").read_text())
        self.assertEqual(written, expected)
        self.assertEqual(before.keys() - after.keys(), set())
        self.assertEqual(self.get("packages"), dict.fromkeys(
            ("datacenter-gpu-manager-exporter", EXPORTER, "python3-pynvml"), "installed"))
        self.assertEqual(sorted(p.name for p in (self.root / STATE[1:]).iterdir()), ["files", "record"])

    def test_the_record_says_which_script_ran(self):
        self.assert_applies()
        lines = self.record().splitlines()
        self.assertTrue(lines[0].endswith(f" apply '{DISPLAY}', script {IDENTITY}"), lines[0])
        self.assertTrue(lines[-1].endswith(" apply: done"))

    def test_restarts_only_the_collection_in_order(self):
        self.assert_applies()
        self.assertEqual(self.systemctl("restart"), RESTARTS)
        self.assertEqual(self.systemctl("start", "stop", "try-restart", "reboot", "kill", "disable"), [])
        self.assertEqual([c[-1] for c in self.get("calls") if c[:2] == ["systemctl", "enable"]],
                         ["gpu-processes.service", "snucse-metrics-token.service"])
        calls = self.get("calls")
        order = [["systemctl", "daemon-reload"], ["systemctl", "restart", "snucse-metrics-token.service"],
                 ["systemctl", "restart", "prometheus-node-exporter.service"]]
        self.assertEqual(sorted(order, key=calls.index), order)

    def test_a_second_apply_changes_and_restarts_nothing(self):
        self.assert_applies()
        before = self.snapshot()
        self.set(answers={"nvidia-smi": [0, smi((PROCESS.format(7, "C"), ""))]})  # work runs now
        result = self.assert_applies()
        self.assertEqual(result.stdout, "apply: nothing to change\n")
        self.assertEqual(self.snapshot(), before)
        self.assert_read_only()
        for arguments in (("check",), ("check", DISPLAY)):
            result = self.run_script(*arguments)
            self.assertEqual(result.returncode, DONE)
            self.assertTrue(result.stdout.endswith("check: nothing to change\n"))

    def test_apt_is_asked_for_the_two_packages_and_nothing_more(self):
        self.assert_applies()
        calls = [call for call in self.get("calls") if call[0] == "apt-get"]
        self.assertEqual(len(calls), 4)
        for call in calls:
            for option in ("--no-install-recommends", "--no-upgrade", "--no-remove"):
                self.assertIn(option, call)
        for call in calls[1:]:
            self.assertEqual(call[-3:], ["install", EXPORTER, "python3-pynvml"])
        self.assertNotIn("Debug::NoLocking=true", calls[-1])
        # needrestart would restart other services of the instance
        self.assertEqual(self.get("apt_environment"), {
            "DEBIAN_FRONTEND": "noninteractive", "NEEDRESTART_SUSPEND": "1", "NEEDRESTART_MODE": "l"})

    def test_the_owners_hooks_run_for_the_installation_alone(self):
        self.assertEqual(self.run_script("check").returncode, CHANGES)
        self.assertEqual(self.get("hooks"), [])
        self.assertFalse(self.there("/var/log/apt"))
        self.assert_applies()
        self.assertEqual(len(self.get("hooks")), 6)
        self.assertTrue(self.there("/var/log/apt/history.log"))

    def test_only_the_changed_files_are_flushed(self):
        """The instance's sync flushes every filesystem, whatever files it is given."""
        self.assert_applies()
        self.assertEqual([call for call in self.get("calls") if call[0] == "sync"], [])

    def test_a_missing_module_beside_an_exporter_with_older_settings(self):
        self.assert_applies()
        packages = self.get("packages")
        del packages["python3-pynvml"]
        self.set(packages=packages)
        for path in (*PACKAGE_FILES["python3-pynvml"], TRACES[3]):
            (self.root / path[1:]).unlink()
        later = self.script.replace("--collector.loadavg ", "")
        self.assertNotEqual(later, self.script)
        self.assert_applies(script=later)
        self.assertNotIn("loadavg", self.text(NODE_DEFAULTS))
        self.set(exporter_starts=[])  # the last one rightly read other settings than this repository's

    def test_the_directory_for_temporary_files_is_closed_to_others(self):
        put(self.bin, "ss", '#!/bin/sh\n/usr/bin/stat -c %a "$TMPDIR" >"$0.mode"\n', 0o755)
        self.assert_applies()
        self.assertEqual((self.bin / "ss.mode").read_text(), "700\n")

    def test_the_owners_empty_directories_stay(self):
        """The package's script takes them along when it is installed."""
        for path in ("/etc/systemd/system/own.target.wants", "/etc/systemd/user/own.target.wants"):
            (self.root / path[1:]).mkdir(parents=True)
            (self.root / path[1:]).chmod(0o750)
        self.assert_applies()
        for path in ("/etc/systemd/system/own.target.wants", "/etc/systemd/user/own.target.wants"):
            self.assertEqual((self.root / path[1:]).stat().st_mode & 0o7777, 0o750)

    def test_needrestarts_note_is_removed_only_if_it_is_ours(self):
        self.assert_applies()
        self.assertFalse(self.there("/run/needrestart/unpacked"))
        self.setUp()
        put(self.root, "/run/needrestart/unpacked", "")
        self.assert_applies()
        self.assertTrue(self.there("/run/needrestart/unpacked"))

    def test_a_package_that_is_there_is_not_asked_for(self):
        self.set(packages={**self.get("packages"), "python3-pynvml": "installed"})
        self.assert_applies()
        for call in self.get("calls"):
            self.assertNotIn("python3-pynvml", call if call[0] == "apt-get" else [])

    def test_the_package_starts_the_exporter_with_our_settings(self):
        self.assert_applies()
        self.assertEqual(len(self.get("exporter_starts")), 2)  # the package's and ours; tearDown looks at what they read
        self.assertFalse(self.there(NODE_DEFAULTS + ".dpkg-dist"))

    def test_only_what_changed_is_restarted(self):
        self.assert_applies()
        self.assert_applies("Another text")
        self.assertEqual(self.text("/etc/snucse-cloud/image"), "Another text\n")
        self.assertEqual(self.systemctl("restart"), [])
        later = self.script.replace("#|  scrape_interval: 30s", "#|  scrape_interval: 60s")
        self.assertNotEqual(later, self.script)
        self.assert_applies("Another text", script=later)
        self.assertEqual(self.systemctl("restart"), ["vmagent"])

    def test_an_instance_without_a_gpu(self):
        put(self.root, "/sys/bus/pci/devices/0/vendor", "0x1af4\n")
        self.set(skipped=["gpu-processes.service", "nvidia-dcgm-exporter.service"], answers={"nvidia-smi": [9, "no"]})
        self.assert_applies()

    def test_without_zsh_its_profile_is_not_made(self):
        (self.root / "etc/zsh/zprofile").unlink()
        self.assert_applies()
        self.assertFalse(self.there("/etc/zsh/zprofile"))

    def test_the_owners_zsh_profile_keeps_its_text(self):
        put(self.root, "/etc/zsh/zprofile", "export OWN=1")
        self.assert_applies()
        self.assertEqual(self.text("/etc/zsh/zprofile"), "export OWN=1\n" + guest("zprofile"))


class SettingsTest(InstanceTest):
    """vmagent's settings, which the boot step owns from now on."""

    def test_a_token_that_is_there_is_used_at_once(self):
        self.set(token_step={SETTINGS: TOKEN_SETTINGS, "/etc/vmagent/remote-write-token": "t"})
        self.assert_applies()
        self.assertEqual(self.text(SETTINGS), TOKEN_SETTINGS)
        self.assertIn("vmagent has new settings", self.record())
        # only the settings are new: vmagent alone is restarted
        self.setUp()
        self.assert_applies()
        self.set(token_step={SETTINGS: TOKEN_SETTINGS, "/etc/vmagent/remote-write-token": "t"})
        self.assert_applies("Another text")
        self.assertEqual(self.systemctl("restart"), ["vmagent"])
        self.assertEqual(self.run_script("check").returncode, DONE)

    def test_a_step_that_fails_is_told_and_the_rest_is_done(self):
        self.set(token_step_fails=True)
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertIn("the step that takes the metrics token failed", result.stdout)
        self.assertIn("apply: done, except for the step that takes the metrics token", result.stdout.splitlines()[-1])
        self.assertEqual(self.systemctl("restart"), RESTARTS)
        self.assertEqual(self.text(SETTINGS), OLD_SETTINGS)

    def test_settings_that_somebody_edited_are_kept_as_a_copy(self):
        for edited in (OLD_SETTINGS.replace("metrics.example", "elsewhere"), OLD_SETTINGS.replace("1-2", "9-9"),
                       "# mine\n" + OLD_SETTINGS, TOKEN_SETTINGS + "MORE=1\n"):
            with self.subTest(edited=edited):
                self.setUp()
                put(self.root, SETTINGS, edited)
                self.set(token_step={SETTINGS: OLD_SETTINGS})
                self.assertIn("replace /etc/default/vmagent, which somebody edited", self.run_script("check").stdout)
                self.assert_applies()
                (copy,) = (self.root / STATE[1:]).glob("vmagent-settings.*")
                self.assertEqual(copy.read_text(), edited)
                self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
                self.assertIn(f"the edited text is in {STATE}/{copy.name}", self.record())
                self.assertEqual(self.run_script("check").returncode, DONE)

    def test_an_edit_alone_is_something_to_do(self):
        self.assert_applies()
        put(self.root, SETTINGS, "VMAGENT_ARGS=\n")
        self.assertEqual(self.run_script("check").returncode, CHANGES)

    def test_both_forms_of_the_boot_steps_are_no_edit(self):
        for text in (OLD_SETTINGS, TOKEN_SETTINGS):
            put(self.root, SETTINGS, text)
            self.assertNotIn("somebody edited", self.run_script("check").stdout)


class RefusalTest(InstanceTest):
    def test_another_process_holds_a_package_lock(self):
        for path in LOCKS:
            # in a process of its own: a process that closes the file, as snapshot does, lets go of its lock
            put(self.root, path, "")
            holder = subprocess.Popen(
                [sys.executable, "-c", "import fcntl, sys; stream = open(sys.argv[1], 'r+'); "
                 "fcntl.lockf(stream, fcntl.LOCK_EX); print(flush=True); sys.stdin.read()", self.root / path[1:]],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            )
            with self.subTest(path=path), holder:
                holder.stdout.readline()
                self.assert_refused("the package system is in use", path)

    def test_a_broken_package_system(self):
        self.set(packages={**self.get("packages"), "other": "half-configured"})
        self.assert_refused("the package system is broken", "other is half-configured")

    def test_triggers_that_somebody_else_left(self):
        for status in ("triggers-pending", "triggers-awaited"):
            self.set(packages={**self.get("packages"), "man-db": status})
            self.assert_refused("triggers of man-db wait to be processed; to clear them",
                                "run: sudo dpkg --triggers-only --pending")
        self.set(packages={**self.get("packages"), "man-db": "triggers-pending", "other": "unpacked"})
        self.assert_refused("the package system is broken, dpkg --audit says: ", "other is unpacked")

    def test_an_interrupted_dpkg(self):
        put(self.root, "/var/lib/dpkg/updates/0001", "")
        self.assert_refused("dpkg was interrupted")

    def test_not_one_of_our_images(self):
        (self.root / "usr/local/bin/vmagent").rename(self.root / "moved")
        self.assert_refused("no /usr/local/bin/vmagent")
        (self.root / "moved").rename(self.root / "usr/local/bin/vmagent")
        put(self.root, "/etc/passwd", "root:x:0:0::/root:/bin/sh\n")
        self.assert_refused("no user vmagent")
        put(self.root, "/etc/passwd", "vmagent:x:999:999::/:/x\n")
        self.set(packages={"datacenter-gpu-manager-exporter": "config-files"})
        self.assert_refused("no package datacenter-gpu-manager-exporter")

    def test_packages_that_cannot_be_had(self):
        self.set(network=False)
        self.assert_refused("apt cannot install prometheus-node-exporter python3-pynvml")
        self.set(network=True, downloads=False)
        self.assert_refused("prometheus-node-exporter python3-pynvml cannot be downloaded")

    def test_apt_would_do_more(self):
        for line, reason in (
            ("Inst libc6 [2.1] (2.2 Ubuntu:26.04 [amd64])", "also install or upgrade libc6"),
            ("Inst other (2.2 Ubuntu:26.04 [amd64])", "also install or upgrade other"),
            ("Inst python3-pynvml [1] (2.2 Ubuntu:26.04 [all])", "also install or upgrade python3-pynvml"),
            ("Remv nvidia-utils-620-server [1]", "apt would remove nvidia-utils-620-server"),
        ):
            with self.subTest(line=line):
                self.set(apt_also=[line])
                self.assert_refused(reason)

    def test_packages_of_another_archive(self):
        self.set(origin="Somebody:1/stable")
        self.assert_refused("apt would take prometheus-node-exporter from another archive")

    def test_files_with_other_content(self):
        paths = (*IMAGE_FILES, TOKEN_STEP, TOKEN_UNIT)
        for path in paths:
            old = self.text(path) if self.there(path) else ""
            put(self.root, path, old + "# the owner's line\n")
        self.assert_refused(*(f"refused  {path}: exists with other content that is not ours\n" for path in paths))

    def test_one_such_file_is_enough(self):
        put(self.root, "/etc/claude-code/CLAUDE.md", "own\n")
        self.assert_refused("/etc/claude-code/CLAUDE.md: exists")

    def test_the_owners_node_exporter(self):
        packaged_files(self.root)
        self.set(packages={**self.get("packages"), EXPORTER: "installed"})
        self.assert_refused(f"{NODE_DEFAULTS}: exists with other content")

    def test_a_file_changed_after_the_retrofit(self):
        self.assert_applies()
        put(self.root, NODE_DEFAULTS, "ARGS=\n")
        self.assert_refused(f"{NODE_DEFAULTS}: exists with other content")

    def test_links(self):
        put(self.root, "/home/ubuntu/rules", guest("metrics-policy.txt"))
        target = self.root / "etc/ampcode/AGENTS.md"
        target.parent.mkdir()
        target.symlink_to(self.root / "home/ubuntu/rules")
        self.assert_refused("/etc/ampcode/AGENTS.md: exists with other content")
        target.unlink()
        target.parent.rmdir()
        target.parent.symlink_to(self.root / "home/ubuntu")
        self.assert_refused("/etc/ampcode/AGENTS.md: /etc/ampcode is not a plain directory")
        target.parent.unlink()
        profile = self.root / "etc/zsh/zprofile"
        profile.unlink()
        profile.symlink_to(self.root / "home/ubuntu/.zprofile")
        self.assert_refused("/etc/zsh/zprofile: a link")

    def test_a_masked_unit(self):
        self.set(enabled={**self.get("enabled"), "nvidia-dcgm-exporter.service": "masked"})
        self.assert_refused("nvidia-dcgm-exporter.service is masked")

    def test_something_else_on_the_port(self):
        self.set(listening="LISTEN 0 4096 *:9100 *:*\n")
        self.assert_refused("port 9100")

    def test_a_node_exporter_that_would_not_read_our_settings(self):
        for old, new in (("$ARGS", "$OTHER"), ("EnvironmentFile=", "EnvironmentFile=-"), ("EnvironmentFile=", "#")):
            with self.subTest(new=new):
                files = {**PACKAGE_FILES[EXPORTER], NODE_UNIT: NODE_UNIT_TEXT.replace(old, new)}
                self.set(package_files={**PACKAGE_FILES, EXPORTER: files})
                self.assert_refused("would not start with our settings")

    def test_a_left_over_version_of_the_defaults_file(self):
        put(self.root, NODE_DEFAULTS + ".dpkg-dist", "own\n")
        self.assert_refused(NODE_DEFAULTS + ".dpkg-dist: exists")

    def test_a_package_that_starts_the_exporter_differently(self):
        put(self.root, "/usr/lib/systemd/system/nvidia-dcgm-exporter.service", "ExecStart=/other\n")
        self.assert_refused("nvidia-dcgm-exporter.service: expected")

    def test_another_run_at_work(self):
        with (self.root / "usr/local/bin/vmagent").open() as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            before = self.snapshot()
            for arguments in (("apply", DISPLAY), ("check",)):
                result = self.run_script(*arguments)
                self.assertEqual(result.returncode, REFUSED)
                self.assertIn("a check or another run of this script is at work", result.stdout)
            self.assertEqual(self.snapshot(), before)
            # two that only look do not mind each other, and a run that changes something waits for both
            fcntl.flock(stream, fcntl.LOCK_SH)
            self.assertEqual(self.run_script("check").returncode, CHANGES)
            self.assertEqual(self.apply().returncode, REFUSED)


class WorkTest(InstanceTest):
    """Work on a GPU in the instance's own namespaces is left running. Nothing is touched while GPU work runs in
    a container or in namespaces of its own, while any container runs, or while nobody can tell."""

    OURS = {"pid": "pid:[4026531836]", "cgroup": "cgroup:[4026531835]"}

    def process(self, number, **namespaces):
        """A process with the namespaces of the first one, but for those given; None: it has no such link."""
        directory = self.root / f"proc/{number}/ns"
        directory.mkdir(parents=True, exist_ok=True)
        for kind, ours in self.OURS.items():
            link = directory / kind
            if link.is_symlink():
                link.unlink()
            target = namespaces.get(kind, ours)
            if target is not None:
                link.symlink_to(target)

    def test_processes_on_a_gpu_in_the_open_are_left_running(self):
        self.process(1)
        self.process(4711)
        for kind in ("C", "G", "C+G", "M+C"):
            for cards in (
                [(PROCESS.format(4711, kind), ACCOUNTED.format(99))],
                [("", ACCOUNTED.format(99)), (PROCESS.format(4711, kind), "")],
            ):
                self.set(answers={"nvidia-smi": [0, smi(*cards)]})
                result = self.run_script("check")
                self.assertEqual(result.returncode, CHANGES, result.stdout)
                self.assertIn("note     GPU work runs and is left running, processes: 4711 \n", result.stdout)
                self.assertTrue(result.stdout.endswith("check: apply would make these changes\n"))
                self.assert_read_only()
        result = self.assert_applies()
        self.assertEqual(result.stdout.count("GPU work runs and is left running, processes: 4711 \n"), 1)
        self.assertIn("GPU work runs and is left running, processes: 4711", self.record())
        self.assertTrue(result.stdout.endswith("apply: done\n"))

    def test_processes_on_a_gpu_in_a_container(self):
        """One process in namespaces of its own is enough, whatever made them."""
        self.process(1)
        self.process(4712)
        for namespaces in ({"pid": "pid:[4026532201]"}, {"cgroup": "cgroup:[4026532203]"}, {"pid": None}, {"cgroup": None}):
            self.process(4711, **namespaces)
            for cards in (
                [(PROCESS.format(4711, "C"), ACCOUNTED.format(99))],
                [(PROCESS.format(4712, "C"), ""), (PROCESS.format(4711, "C"), "")],
            ):
                self.set(answers={"nvidia-smi": [0, smi(*cards)]})
                self.assert_refused("GPU work runs in a container or in namespaces of its own, processes: 4711 \n")
        # and in one line, as older drivers and a log's filter may have it
        self.set(answers={"nvidia-smi": [0, "".join(smi((PROCESS.format(4711, "C"), ACCOUNTED.format(99))).split())
                                         .replace("<gpuid", "<gpu id")]})
        self.assert_refused("GPU work runs in a container or in namespaces of its own, processes: 4711 \n")

    def test_the_first_process_without_its_namespaces_to_compare(self):
        self.process(4711)
        self.set(answers={"nvidia-smi": [0, smi((PROCESS.format(4711, "C"), ""))]})
        self.assert_refused("GPU work runs in a container or in namespaces of its own, processes: 4711 \n")

    def test_a_listed_process_that_has_ended_is_no_work(self):
        self.process(1)
        self.set(answers={"nvidia-smi": [0, smi((PROCESS.format(4711, "C"), ""))]})
        result = self.run_script("check")
        self.assertEqual(result.returncode, CHANGES, result.stdout)
        self.assertNotIn("GPU work", result.stdout)

    def test_work_that_has_ended_is_no_work(self):
        """The collector turns accounting on, and from then on the cards keep a list of it."""
        for cards in ([("", ACCOUNTED.format(99) + ACCOUNTED.format(98))], [("", ACCOUNTED.format(99)), ("", "")]):
            self.set(answers={"nvidia-smi": [0, smi(*cards)]})
            self.assertEqual(self.run_script("check").returncode, CHANGES)

    def test_an_answer_without_processes(self):
        for answer in ("", IDLE_GPU.replace("<processes>\n\t\t", "<processes>N/A")):
            self.set(answers={"nvidia-smi": [0, answer]})
            self.assert_refused("cannot tell whether GPU work runs")

    def test_a_driver_out_of_step(self):
        self.set(answers={"nvidia-smi": [18, "Failed to initialize NVML: Driver/library version mismatch\nmore\n"]})
        self.assert_refused("nvidia-smi fails: Failed to initialize NVML: Driver/library version mismatch", "a reboot first")

    def test_a_hung_nvidia_smi(self):
        """It ignores TERM. Here it ends by itself after all if nobody kills it, and the times are short."""
        put(self.bin, "nvidia-smi", f"#!/bin/sh\ntrap '' TERM\nfor i in 1 2 3 4; do /usr/bin/sleep 1; done\n: >\"$0.outlived\"\ncat <<'END'\n{IDLE_GPU}END\n", 0o755)
        (self.bin / "timeout").unlink()
        put(self.bin, "timeout", '#!/bin/sh\nif [ "$1" = -k ]; then shift 3; exec /usr/bin/timeout -k 1 1 "$@"; fi\n'
            'shift; exec /usr/bin/timeout 1 "$@"\n', 0o755)
        result = self.run_script("check")
        self.assertEqual(result.returncode, REFUSED, result.stdout)
        self.assertIn("nvidia-smi fails", result.stdout)
        self.assertFalse((self.bin / "nvidia-smi.outlived").exists())

    def test_a_containers_own_process(self):
        for name in ("containerd-shim", "conmon", "conmonrs", "crun"):
            put(self.root, "/proc/4711/comm", f"{name}\n")
            self.assert_refused(f"containers run: {name}, process 4711")

    def runtime(self, name, service=None, answer=(0, "")):
        self.stand_in(name)
        if service:
            self.set(units={**self.get("units"), f"{service}.service": {"skipped": False, "started": 0, "fails_after": None}})
        self.set(answers={**self.get("answers"), name: answer})

    def test_each_runtime_is_asked(self):
        (self.root / "var/lib/containers/storage").mkdir(parents=True)
        for client, service, name in (("docker", "docker", "docker"), ("crictl", "crio", "CRI-O"), ("podman", None, "podman")):
            with self.subTest(client=client):
                self.runtime(client, service, (0, "0a1b\n"))
                self.assert_refused(f"containers of {name} run: 0a1b")
                self.runtime(client, service, (1, "no connection\n"))
                self.assert_refused(f"cannot tell whether containers run: {name} does not answer: no connection")
                self.runtime(client, service)
                self.assertEqual(self.run_script("check").returncode, CHANGES)

    def test_containerd_is_asked_for_each_namespace(self):
        self.runtime("ctr", "containerd", (0, "moby\n"))
        self.assert_refused("containers of containerd (moby) run: moby")
        self.assertIn(["ctr", "--namespace", "moby", "tasks", "list", "--quiet"], self.get("calls"))
        self.runtime("ctr", "containerd", (1, "no\n"))
        self.assert_refused("cannot tell whether containers run: containerd does not answer: no")

    def test_a_runtime_without_its_client(self):
        self.runtime("docker", "docker")
        (self.bin / "docker").unlink()
        self.assert_refused("cannot tell whether containers run: docker does not answer")

    def test_a_runtime_that_is_not_in_use_is_left_alone(self):
        """Asking would start docker through its socket, and make podman set up its storage."""
        for client in ("docker", "podman"):
            self.runtime(client, answer=(1, "asked"))
        self.assertEqual(self.run_script("check").returncode, CHANGES)
        self.assertEqual([call for call in self.get("calls") if call[0] in ("docker", "podman")], [])

    def warnings(self, text):
        return [line for line in text.splitlines() if "WARNING container" in line]

    def test_a_container_that_runs_through_a_reload(self):
        for moment, change, status in (
            ("package start", {}, DONE),
            ("daemon-reload", {}, DONE),
            ("disable", {"enable_fails": ["snucse-metrics-token.service"]}, STOPPED),  # while it is undone
        ):
            with self.subTest(moment=moment):
                self.setUp()
                self.set(appears=[moment, "/proc/4711/comm", "containerd-shim\n"], **change)
                result = self.apply()
                self.assertEqual(result.returncode, status, result.stdout)
                (warning,) = self.warnings(self.record())
                self.assertRegex(warning, r"WARNING container: containerd-shim, process 4711; systemd was reloaded at \d\d:\d\d:\d\dZ while it ran")
                self.assertIn("may have no access to the GPU until the container is restarted", warning)
                # before the last line, which says how the run ended
                *_, told, last = result.stdout.splitlines()
                self.assertTrue(told.startswith("WARNING container: "), result.stdout)
                self.assertTrue(last.startswith("apply: done" if status == DONE else "apply: stopped while "), last)
                self.assertTrue(self.record().splitlines()[-1].endswith(last))

    def test_a_container_that_starts_after_the_last_reload_is_not_at_risk(self):
        self.set(appears=["show", "/proc/4711/comm", "containerd-shim\n"])
        result = self.assert_applies()
        self.assertIsNone(self.get("appears"))
        self.assertEqual(self.warnings(result.stdout + self.record()), [])

    def test_a_container_that_appears_while_the_exporter_is_watched(self):
        """An exporter that does not run is disabled, which reloads systemd once more."""
        self.set(breaks={f"{EXPORTER}.service": [NODE_DEFAULTS, "9100", 3, 10]},
                 appears=["sleep", "/proc/4711/comm", "containerd-shim\n"])
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        (warning,) = self.warnings(self.record())
        self.assertIn("containerd-shim, process 4711", warning)

    def test_no_warning_without_a_reload(self):
        self.assert_applies()
        put(self.root, f"{STATE}/pending", "vmagent\n")
        self.set(appears=["restart", "/proc/4711/comm", "containerd-shim\n"])
        result = self.assert_applies()
        self.assertEqual(self.systemctl("restart"), ["vmagent"])
        self.assertEqual(self.warnings(result.stdout), [])

    def reloads(self):
        return len([call for call in self.get("calls") if call[:2] == ["systemctl", "daemon-reload"]])

    def test_systemd_is_reloaded_only_for_units(self):
        self.assert_applies()
        self.assertEqual(self.reloads(), 1)
        self.assert_applies("Another text")
        self.assertEqual(self.reloads(), 0)

    def test_a_reload_that_a_cut_off_run_owes(self):
        self.killed = True
        self.set(signals=[["daemon-reload", signal.SIGKILL]])
        self.apply()
        self.assert_applies()
        self.assertEqual(self.reloads(), 1)

    def test_all_is_looked_at_again_after_the_download(self):
        for path, text, reason in (
            ("/proc/4711/comm", "conmon\n", "containers run: conmon"),
            ("/var/lib/dpkg/updates/0001", "", "dpkg was interrupted"),
        ):
            with self.subTest(path=path):
                self.setUp()
                self.set(appears=["download", path, text])
                result = self.apply()
                self.assertEqual(result.returncode, REFUSED)
                self.assertIn(reason, result.stdout)
                self.assertFalse(self.there(STATE))


class PackageTest(InstanceTest):
    """What would make the two packages fail, or take over something of the owner's, is found before."""

    def account(self, user="", group=""):
        put(self.root, "/etc/passwd", "vmagent:x:999:999::/:/x\n" + user)
        put(self.root, "/etc/group", "root:x:0:\n" + group)

    def test_an_account_that_the_package_cannot_use(self):
        system = f"prometheus:x:{os.getuid() if 100 <= os.getuid() <= 999 else 120}:125::/:/x\n"
        for user, group in (
            ("prometheus:x:1001:1001::/home/p:/bin/sh\n", "prometheus:x:1001:\n"),
            (system, ""),
            (system, "prometheus:x:1001:\n"),
            ("", "prometheus:x:1001:\n"),
        ):
            with self.subTest(user=user, group=group):
                self.account(user, group)
                self.assert_refused("the user or group prometheus is not a system account")
        for user, group in ((system, "prometheus:x:125:\n"), ("", "prometheus:x:125:\n")):
            self.account(user, group)
            self.assertEqual(self.run_script("check").returncode, CHANGES)

    def test_directories_that_are_not_the_packages(self):
        for path in ("/var/lib/prometheus", "/var/log/prometheus"):
            (self.root / path[1:]).mkdir(parents=True)
            self.assert_refused(f"{path}: exists and is not the user prometheus's")
            self.account("prometheus:x:120:125::/:/x\n", "prometheus:x:125:\n")
            self.assert_refused(f"{path}: exists and is not the user prometheus's")
            self.account()
            (self.root / path[1:]).rmdir()

    def test_what_the_packages_removal_would_delete(self):
        for path in ("/var/lib/prometheus/node-exporter/own.prom", "/var/log/prometheus/prometheus-node-exporter.log.1"):
            put(self.root, path, "")
        self.assert_refused("/var/lib/prometheus/node-exporter: exists without the package",
                            "/var/log/prometheus/prometheus-node-exporter.log.1: exists without the package")

    def test_files_at_the_packages_paths(self):
        paths = ("/usr/bin/prometheus-node-exporter", NODE_UNIT, "/usr/lib/python3/dist-packages/pynvml.py")
        for path in paths:
            put(self.root, path, NODE_UNIT_TEXT)
        self.assert_refused(*(f"{path}: exists, and a package to install has a file" for path in paths))

    def test_what_a_removed_package_left(self):
        self.set(packages={**self.get("packages"), EXPORTER: "config-files"})
        self.assert_refused("the package prometheus-node-exporter is there, but not installed: config-files")

    def test_another_python(self):
        python = self.root / "usr/bin/python3"
        python.unlink()
        python.symlink_to("/opt/conda/bin/python3")
        self.assert_refused("/usr/bin/python3 is not the distribution's")
        python.unlink()
        python.symlink_to("python3.14")
        self.set(verify="??5??????   /usr/bin/python3.14\n")
        self.assert_refused("/usr/bin/python3 is not the distribution's")

    def test_too_little_space(self):
        for path, needed in (("/", 200), ("/var", 200), ("/var/tmp", 600)):
            with self.subTest(path=path):
                self.set(free={path: needed - 1})
                self.assert_refused(f"{path} has {needed - 1} MiB free, and {needed} are needed")


class UnitTest(InstanceTest):
    """Units that the owner changed."""

    def test_a_unit_in_front_of_the_packages(self):
        for path in (
            "/etc/systemd/system/nvidia-dcgm-exporter.service",
            f"/etc/systemd/system/{EXPORTER}.service",
            "/run/systemd/system/vmagent.service",
            "/usr/local/lib/systemd/system/nvidia-dcgm.service",
        ):
            with self.subTest(path=path):
                target = put(self.root, path, "[Service]\n")
                self.assert_refused(f"{path}: comes before the unit")
                target.unlink()

    def test_a_drop_in(self):
        for directory, service in (
            (f"/etc/systemd/system/{EXPORTER}.service.d", EXPORTER),
            ("/run/systemd/system/vmagent.service.d", "vmagent"),
            ("/etc/systemd/system.control/gpu-processes.service.d", "gpu-processes"),
            ("/etc/systemd/system/nvidia-dcgm-.service.d", "nvidia-dcgm-exporter"),
            ("/etc/systemd/system/dcgm.service.d", "nvidia-dcgm"),
            ("/etc/systemd/system/service.d", "vmagent"),
        ):
            with self.subTest(directory=directory):
                target = put(self.root, f"{directory}/override.conf", "[Service]\n")
                self.assert_refused(f"{directory}/override.conf: a drop-in, not ours, for {service}")
                target.unlink()

    def test_other_files_beside_our_drop_in_are_none(self):
        self.assert_applies()
        put(self.root, f"/etc/systemd/system/{EXPORTER}.service.d/override.conf~", "")
        self.assertEqual(self.run_script("check").returncode, DONE)


class FailureTest(InstanceTest):
    """What was running runs on, the script says where it stopped, and a later apply finishes the work."""

    def tearDown(self):
        super().tearDown()
        if not self.killed:
            self.assert_no_unit_without_its_file()
        if self.active(EXPORTER):
            self.assertEqual(self.text(NODE_DEFAULTS), guest("prometheus-node-exporter.default"))

    def assert_no_unit_without_its_file(self):
        """Neither known to systemd nor running."""
        self.assertEqual([path for path in self.get("loaded") if not Path(path).exists()], [])
        for name in ("gpu-processes", "snucse-metrics-token"):
            if f"{name}.service" in self.get("units"):
                self.assertTrue(self.there(f"/etc/systemd/system/{name}.service"))

    def assert_as_before(self, before, account=()):
        """Every file and directory, and no package, unit or trace of ours but the record."""
        ours = ("/etc/snucse-cloud", STATE, f"{STATE}/record", "/var/log", "/var/log/apt", "/var/log/apt/history.log", *account)
        after = {path: (value[0], value[2]) for path, value in self.snapshot().items() if path not in ours}
        self.assertEqual(after, {path: (v[0], v[2]) for path, v in before.items() if path not in ours})
        self.assertEqual(self.get("packages"), {"datacenter-gpu-manager-exporter": "installed"})
        self.assertEqual([unit for unit, value in self.get("enabled").items() if value == "enabled"], self.running())
        for unit in self.running():
            self.assertTrue(self.active(unit.removesuffix(".service")))
        self.assertEqual(self.systemctl("restart"), [])

    def running(self):
        return ["nvidia-dcgm.service", "nvidia-dcgm-exporter.service", "vmagent.service"]

    def assert_undone(self, result, step, *besides):
        self.assertEqual(result.returncode, STOPPED, result.stdout + result.stderr)
        besides = ", ".join((STATE, "apt's and dpkg's logs", *besides))
        self.assertTrue(result.stdout.splitlines()[-1].endswith(
            f"apply: stopped while {step}; no service was restarted; everything is as before, except for {besides}"), result.stdout)

    def assert_finishes(self):
        self.assert_applies()
        for path, (mode, content) in IMAGE_FILES.items():
            self.assertEqual(self.text(path), content)
        self.assertEqual(self.run_script("check").returncode, DONE)
        self.assertEqual(sorted(p.name for p in (self.root / STATE[1:]).iterdir()), ["files", "record"])

    INSTALLING = "installing packages (prometheus-node-exporter python3-pynvml)"

    def test_in_the_package_step(self):
        for name, change, installed in (
            ("before unpacking", {"apt_fails": True}, False),
            ("the first script before the start", {"postinst": {EXPORTER: ["false", "true"]}}, True),
            ("the first script after the start", {"postinst": {EXPORTER: ["true", "false"]}}, True),
            ("the second script", {"postinst": {"python3-pynvml": ["false", "true"]}}, True),
        ):
            with self.subTest(name=name):
                self.setUp()
                before = self.snapshot()
                self.set(**change)
                result = self.apply()
                self.assert_undone(result, self.INSTALLING)
                self.assert_as_before(before)
                self.assertFalse(self.active(EXPORTER))
                self.assertIn(
                    "packages: removed again what this script installed (prometheus-node-exporter python3-pynvml); "
                    "dpkg --audit: clean" if installed else "packages: none was there to remove; dpkg --audit: clean",
                    self.record())
                self.set(apt_fails=False, postinst={})
                self.assert_finishes()

    def test_the_account_that_the_package_made_is_told(self):
        before = self.snapshot()
        self.set(postinst={EXPORTER: [
            'echo prometheus:x:120:125::/:/x >>"$ROOT/etc/passwd"; echo prometheus:x:125: >>"$ROOT/etc/group"; exit 1', ""]})
        self.assert_undone(self.apply(), self.INSTALLING, "the user prometheus", "the group prometheus")
        self.assert_as_before(before, account=("/etc/passwd", "/etc/group"))
        self.set(postinst={})
        self.assert_finishes()

    def test_dpkg_is_busy_at_the_removal(self):
        before = self.snapshot()
        self.set(postinst={EXPORTER: ["true", "false"]}, dpkg_busy=3)
        self.assert_undone(self.apply(), self.INSTALLING)
        self.assert_as_before(before)

    def scripts(self):
        return sorted(path.name for path in (self.root / "var/lib/dpkg/info").iterdir())

    def test_dpkg_stays_busy(self):
        """Nothing is forced: the packages keep their scripts, and the last line says that they are there."""
        self.set(postinst={EXPORTER: ["true", "false"]}, dpkg_busy=99)
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertEqual(self.scripts(), [f"{package}.{script}" for package in PACKAGE_FILES for script in ("postrm", "prerm")])
        self.assertIn("NOT everything is as before: still there: prometheus-node-exporter python3-pynvml", result.stdout.splitlines()[-1])
        self.assertIn("was locked by another process", self.record())
        self.set(postinst={}, dpkg_busy=0)
        self.assert_finishes()

    def test_a_removal_script_that_fails_does_not_leave_the_package(self):
        for words in (
            "old {} package prerm maintainer script subprocess failed with exit status 1",
            "installed {} package pre-removal script subprocess returned error exit status 1",
            "installed {}:amd64 package post-removal script subprocess returned error exit status 1",
        ):
            with self.subTest(words=words):
                self.setUp()
                before = self.snapshot()
                self.set(postinst={"python3-pynvml": ["true", "false"]}, prerm_fails=[EXPORTER, "python3-pynvml"], prerm_words=words)
                self.assert_undone(self.apply(), self.INSTALLING)
                self.assert_as_before(before)
                self.assertIn(["deb-systemd-helper", "purge", f"{EXPORTER}.service"], self.get("calls"))

    def test_what_is_left_of_a_package_is_told(self):
        """Here the helper that should take the links away does not."""
        put(self.bin, "update-rc.d", "#!/bin/sh\nexit 1\n", 0o755)
        self.set(postinst={EXPORTER: ["true", "false"]}, prerm_fails=[EXPORTER])
        result = self.apply()
        self.assertIn(f"packages: left of them: {TRACES[1]}", result.stdout)
        self.assertIn("NOT everything is as before: see above", result.stdout.splitlines()[-1])

    def test_a_package_that_cannot_be_removed(self):
        self.set(postinst={EXPORTER: ["true", "false"]}, stays=[EXPORTER])
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertIn("packages: could not remove prometheus-node-exporter: ", result.stdout)
        self.assertIn("Read-only file system ; dpkg --audit: prometheus-node-exporter is half-configured", result.stdout)
        self.assertIn("NOT everything is as before: still there: prometheus-node-exporter", result.stdout.splitlines()[-1])
        self.assertEqual(self.scripts(), [f"{EXPORTER}.postrm", f"{EXPORTER}.prerm"])
        self.assertFalse(self.active(EXPORTER))
        self.assertEqual(self.get("enabled")[f"{EXPORTER}.service"], "disabled")
        # for whoever completes the package by hand: dpkg would put its own in place of a file that is not there
        self.assertEqual(self.text(NODE_DEFAULTS), guest("prometheus-node-exporter.default"))
        # the next run takes it up
        self.set(postinst={}, stays=[])
        check = self.run_script("check")
        self.assertEqual(check.returncode, CHANGES, check.stdout)
        self.assertIn("package  remove prometheus-node-exporter, which a run that was cut off left half installed", check.stdout)
        self.assert_finishes()

    def test_the_sums_of_files_that_are_gone_are_forgotten(self):
        """Or a later run would take a file of the owner's with the same text for ours."""
        self.assert_applies()
        known = self.text(f"{STATE}/files")
        self.set(enable_fails=["gpu-processes.service"], enabled={**self.get("enabled"), "gpu-processes.service": "disabled"})
        result = self.apply("Another text")
        self.assertEqual(result.returncode, STOPPED)
        self.assertEqual(self.text("/etc/snucse-cloud/image"), DISPLAY + "\n")
        self.assertEqual(self.text(f"{STATE}/files"), known)

    def test_ended_while_the_package_starts_the_exporter(self):
        for number in (signal.SIGTERM, signal.SIGKILL):
            with self.subTest(number=number):
                self.setUp()
                before = self.snapshot()
                self.set(signals=[["package start", number]])
                result = self.apply()
                self.assertEqual(len(self.get("exporter_starts")), 1)
                if number == signal.SIGTERM:
                    self.assert_undone(result, self.INSTALLING)
                    self.assert_as_before(before)
                else:
                    self.killed = True
                self.assert_finishes()

    def cut_off(self, moment):
        """A run that is killed at the moment."""
        self.killed = True
        self.set(signals=[[moment, signal.SIGKILL]])
        self.assertEqual(self.apply().returncode, -signal.SIGKILL)

    def purged(self):
        return {word for call in self.get("calls") if "--purge" in call for word in call} & set(PACKAGE_FILES)

    def test_half_states_of_a_cut_off_run_are_taken_up(self):
        for status in ("half-installed", "unpacked", "half-configured", "triggers-awaited", "triggers-pending"):
            with self.subTest(status=status):
                self.setUp()
                self.cut_off("unpacked")
                self.set(packages={**self.get("packages"), EXPORTER: status, "python3-pynvml": "installed"})
                check = self.run_script("check")
                self.assertEqual(check.returncode, CHANGES, check.stdout)
                self.assertIn("package  remove prometheus-node-exporter, which a run that was cut off left", check.stdout)
                self.assertEqual(self.purged(), set())
                self.assert_applies()
                self.assertEqual(self.purged(), {EXPORTER})
                self.assertIn("removing prometheus-node-exporter, which", self.record())
                self.assert_finishes()

    def triggers_processed(self):
        return [call for call in self.get("calls") if "--triggers-only" in call]

    def killed_with_triggers(self, moment):
        self.set(triggers="set", packages={**self.get("packages"), "man-db": "installed"})
        self.cut_off(moment)
        self.assertEqual(self.get("packages")["man-db"], "triggers-pending")

    def test_the_triggers_that_a_cut_off_run_set_off(self):
        for moment in ("unpacked", "package start", "triggers"):  # the last: both packages are whole
            with self.subTest(moment=moment):
                self.setUp()
                self.killed_with_triggers(moment)
                check = self.run_script("check")
                self.assertEqual(check.returncode, CHANGES, check.stdout)
                self.assertIn("package  process the pending triggers of man-db, which a run that was cut off left\n", check.stdout)
                self.assertEqual(self.triggers_processed(), [])
                self.assert_applies()
                self.assertEqual(self.triggers_processed(), [["dpkg", "--triggers-only", "man-db"]])
                self.assertFalse(self.there("/run/needrestart/unpacked"))
                self.assertEqual(self.get("trigger_environment"), ["noninteractive", "1", "l"])
                self.assertIn("packages: processed the pending triggers of man-db", self.record())
                self.assertEqual(set(self.get("packages").values()), {"installed"})
                self.assertFalse(self.there(NODE_DEFAULTS + ".dpkg-dist"))
                self.assertEqual(self.run_script("check").returncode, DONE)

    def test_triggers_that_an_undone_installation_set_off(self):
        self.set(triggers="stay", postinst={EXPORTER: ["true", "false"]}, packages={**self.get("packages"), "man-db": "installed"})
        before = self.snapshot()
        self.assert_undone(self.apply(), self.INSTALLING)
        self.assertEqual(self.get("packages").pop("man-db"), "installed")
        self.set(packages={name: state for name, state in self.get("packages").items() if name != "man-db"})
        self.assert_as_before(before)
        self.assertEqual(len(self.triggers_processed()), 1)

    def test_foreign_triggers_beside_ours_after_a_cut_off_run(self):
        for packages in ({"systemd": "triggers-pending", "man-db": "triggers-pending"}, {"systemd": "triggers-pending", "man-db": "installed"}):
            for moment in ("package start", "triggers"):
                with self.subTest(packages=packages, moment=moment):
                    self.setUp()
                    self.killed_with_triggers(moment)
                    self.set(packages={**self.get("packages"), **packages})
                    for left in (self.root / "var/tmp").iterdir():  # which an apply removes whether it refuses or not
                        shutil.rmtree(left)
                    waiting = " ".join(name for name in self.get("packages") if self.get("packages")[name] == "triggers-pending")
                    self.assert_refused(f"triggers of {waiting} wait to be processed; to clear them, run: sudo dpkg --triggers-only --pending")
                    # the owner clears them
                    self.set(packages={**self.get("packages"), "systemd": "installed", "man-db": "installed"})
                    self.assert_finishes()
                    self.assertEqual(self.triggers_processed(), [])

    def test_foreign_triggers_beside_ours_at_an_undo(self):
        self.set(triggers="stay", postinst={EXPORTER: ["true", "false"]},
                 packages={**self.get("packages"), "man-db": "installed"}, appears=["package start", "/foreign-trigger", ""])
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertEqual(self.triggers_processed(), [])
        self.assertRegex(result.stdout.splitlines()[-1], "NOT everything is as before: triggers of man-db systemd wait to be "
                         "processed; to clear them, run: sudo dpkg --triggers-only --pending")

    def test_a_recovery_that_finds_nothing_more_to_do(self):
        self.set(packages={**self.get("packages"), "man-db": "installed"})
        self.assert_applies()
        put(self.root, f"{STATE}/installing", "python3-pynvml\n")
        directory = self.root / "etc/systemd/system/own.target.wants"
        put(self.root, f"{STATE}/directories", f"750 {os.getuid()}:{os.getgid()} {directory}\n")
        self.set(packages={**self.get("packages"), "man-db": "triggers-pending"})
        result = self.assert_applies()
        self.assertEqual(directory.stat().st_mode & 0o7777, 0o750)
        self.assertFalse(self.there(f"{STATE}/directories"))
        self.assertEqual(result.stdout.splitlines()[-1], "apply: nothing to change")
        self.assertTrue(self.record().splitlines()[-1].endswith(" apply: nothing to change"))

    def test_needrestarts_note_after_a_cut_off_run(self):
        """The one that run made goes, and one that was there before it stays."""
        for before in (False, True):
            for moment in ("package start", "triggers", "daemon-reload"):
                with self.subTest(before=before, moment=moment):
                    self.setUp()
                    if before:
                        put(self.root, "/run/needrestart/unpacked", "")
                    self.cut_off(moment)
                    self.assert_applies()
                    self.assertEqual(self.there("/run/needrestart/unpacked"), before)

    def test_triggers_that_fail(self):
        self.killed_with_triggers("package start")
        self.set(trigger_fails=True)
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertIn("packages: the pending triggers of man-db failed: dpkg: error processing package man-db", result.stdout)
        self.assertIn("dpkg --audit: man-db is half-configured", result.stdout)
        self.assertTrue(result.stdout.splitlines()[-1].startswith("apply: stopped at the removal of packages"))
        # the owner puts it right
        self.set(trigger_fails=False, packages={**self.get("packages"), "man-db": "installed"})
        self.assert_finishes()

    def test_triggers_wait_for_a_container_and_the_next_run_processes_them(self):
        self.killed_with_triggers("package start")
        self.set(appears=["purge", "/proc/4711/comm", "containerd-shim\n"])
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertEqual(self.triggers_processed(), [])
        self.assertIn("the pending triggers of man-db were not processed: containers run: containerd-shim", result.stdout)
        (self.root / "proc/4711/comm").unlink()
        self.assert_finishes()

    def test_a_foreign_package_half_done_beside_a_cut_off_run(self):
        self.killed_with_triggers("package start")
        self.set(packages={**self.get("packages"), "other": "half-configured"})
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertEqual(self.triggers_processed(), [])
        self.assertIn("other is half-configured", result.stdout)

    def test_nothing_is_reloaded_or_enabled_when_nothing_was_unpacked(self):
        self.set(apt_fails=True)
        self.assert_undone(self.apply(), self.INSTALLING)
        self.assertEqual([call for call in self.get("calls") if call[0] == "systemctl" and call[1] not in READING], [])

    def test_an_exporter_that_is_removed_is_not_disabled_first(self):
        """That would be one more reload for what the removal does."""
        self.set(postinst={EXPORTER: ["true", "false"]})
        self.assert_undone(self.apply(), self.INSTALLING)
        self.assertEqual((self.systemctl("stop"), self.systemctl("disable")), ([EXPORTER], []))

    def test_an_exporter_that_the_owner_removed_after_a_cut_off_run(self):
        """Removed and not purged: its settings are the owner's."""
        put(self.root, f"{STATE}/installing", f"{EXPORTER}\n")
        put(self.root, NODE_DEFAULTS, "own\n")
        self.set(packages={**self.get("packages"), EXPORTER: "config-files"})
        self.assert_refused("the package prometheus-node-exporter is there, but not installed: config-files",
                            f"{NODE_DEFAULTS}: exists with other content")

    def test_a_refusal_after_a_cut_off_run_touches_nothing(self):
        put(self.root, f"{STATE}/installing", f"{EXPORTER}\n")
        put(self.root, NODE_DEFAULTS, "own\n")
        put(self.root, NODE_DEFAULTS + ".dpkg-dist", "the owner's copy\n")
        put(self.root, NODE_UNIT, NODE_UNIT_TEXT)
        self.set(packages={**self.get("packages"), EXPORTER: "installed"})
        self.assert_refused(f"{NODE_DEFAULTS}: exists with other content")

    def test_the_packages_copy_of_the_settings_goes_and_the_owners_stays(self):
        for text, stays in (('ARGS=""\n', False), ("own\n", True)):
            with self.subTest(text=text):
                self.setUp()
                self.assert_applies()
                put(self.root, f"{STATE}/installing", f"{EXPORTER}\n")
                put(self.root, NODE_DEFAULTS + ".dpkg-dist", text)
                self.assert_applies()
                self.assertEqual(self.there(NODE_DEFAULTS + ".dpkg-dist"), stays)

    def test_undoing_after_a_cut_off_run_that_had_reloaded(self):
        """It had enabled and started units whose files go now."""
        for moment in ("enable", "restart"):
            with self.subTest(moment=moment):
                self.setUp()
                before = self.snapshot()
                self.cut_off(moment)
                self.assertTrue(any("gpu-processes" in path for path in self.get("loaded")))
                self.set(enabled={**self.get("enabled"), "gpu-processes.service": "enabled"}, units={
                    **self.get("units"), "gpu-processes.service": {"skipped": False, "started": 0, "fails_after": None}})
                (self.bin / "mv-fails").write_text(f"{self.root}/etc/snucse-cloud/image")
                self.assertEqual(self.apply("Another text").returncode, STOPPED)
                self.assert_no_unit_without_its_file()
                # the package is there and runs, so what it runs with stays
                self.assertTrue(self.active(EXPORTER))
                for path in (NODE_DEFAULTS, f"/etc/systemd/system/{EXPORTER}.service.d/snucse-cloud.conf"):
                    self.assertTrue(self.there(path), path)
                if not self.there("/etc/systemd/system/gpu-processes.service"):
                    self.assertFalse(self.active("gpu-processes"))
                self.assertEqual(self.text(VMAGENT_UNIT), before[VMAGENT_UNIT][2].decode())
                (self.bin / "mv-fails").unlink()
                self.assert_finishes()

    def test_undoing_reloads_what_the_cut_off_run_had_told_systemd(self):
        """Here with a unit that is only put back, by a run that stops before a reload of its own."""
        self.assert_applies()
        later = self.script.replace("#|RestartSec=10s", "#|RestartSec=11s")
        self.assertNotEqual(later, self.script)
        self.killed = True
        self.set(signals=[["restart", signal.SIGKILL]])
        self.apply(script=later)
        self.assertIn("RestartSec=11s", self.text(VMAGENT_UNIT))
        (self.bin / "mv-fails").write_text(f"{self.root}/etc/snucse-cloud/image")
        self.assertEqual(self.apply("Another text", script=later).returncode, STOPPED)
        self.assertIn("RestartSec=10s", self.text(VMAGENT_UNIT))
        self.assertIn(["systemctl", "daemon-reload"], self.get("calls"))

    def test_empty_directories_of_the_owners_come_back_after_a_cut_off_run(self):
        paths = ("/etc/systemd/system/own.target.wants", "/etc/systemd/user/own.target.wants")
        for moment, more in (
            ("package start", {}),
            ("triggers", {}),
            ("triggers", {"triggers": "set"}),
            ("package start", {"mv": True}),  # and the run after it is undone
        ):
            with self.subTest(moment=moment, more=more):
                self.setUp()
                for path in paths:
                    (self.root / path[1:]).mkdir(parents=True)
                    (self.root / path[1:]).chmod(0o750)
                if "triggers" in more:
                    self.set(triggers="set", packages={**self.get("packages"), "man-db": "installed"})
                self.cut_off(moment)
                self.assertFalse(any(self.there(path) for path in paths))
                if "mv" in more:
                    (self.bin / "mv-fails").write_text(f"{self.root}{VMAGENT_UNIT}")
                    self.assertEqual(self.apply().returncode, STOPPED)
                    (self.bin / "mv-fails").unlink()
                else:
                    self.assert_applies()
                for path in paths:
                    self.assertEqual((self.root / path[1:]).stat().st_mode & 0o7777, 0o750)
                self.assertFalse(self.there(f"{STATE}/directories"))
                self.assert_finishes()

    def test_empty_directories_of_the_owners_stay(self):
        """The helper takes them along, called by the package's script or by this one."""
        for fails in ([], [EXPORTER]):
            with self.subTest(fails=fails):
                self.setUp()
                for path in ("/etc/systemd/system/own.target.wants", "/etc/systemd/user/own.target.wants"):
                    (self.root / path[1:]).mkdir(parents=True)
                    (self.root / path[1:]).chmod(0o750)
                before = self.snapshot()
                self.set(postinst={EXPORTER: ["true", "false"]}, prerm_fails=fails)
                self.assert_undone(self.apply(), self.INSTALLING)
                self.assert_as_before(before)

    def test_a_package_that_the_owner_installed_meanwhile_is_theirs(self):
        self.cut_off("download")
        put(self.root, f"{STATE}/installing", f"{EXPORTER}\npython3-pynvml\nbash\n")
        self.set(packages={**self.get("packages"), "python3-pynvml": "installed", "bash": "half-configured"})
        put(self.root, "/usr/lib/python3/dist-packages/pynvml.py", "module\n")
        # bash is half done, but no package of ours: the package system is the owner's to put right
        result = self.apply()
        self.assertEqual(result.returncode, REFUSED)
        self.assertIn("bash is half-configured", result.stdout)
        self.set(packages={**self.get("packages"), "bash": "installed"})
        self.assert_finishes()
        self.assertEqual(self.get("packages")["python3-pynvml"], "installed")
        self.assertNotIn("removing", self.record())
        # and the list is gone: what becomes of the package from now on is none of our business
        self.set(packages={**self.get("packages"), "python3-pynvml": "half-configured"})
        self.assert_refused("python3-pynvml is half-configured")

    def test_a_list_that_is_left_is_dropped_when_nothing_is_half_done(self):
        self.assert_applies()
        put(self.root, f"{STATE}/installing", "python3-pynvml\n")
        check = self.run_script("check")
        self.assertEqual(check.returncode, CHANGES)
        self.assertIn("record   forget the packages that a run which was cut off was installing", check.stdout)
        self.assert_applies()
        self.assertFalse(self.there(f"{STATE}/installing"))
        self.assertEqual((self.purged(), self.systemctl("restart")), (set(), []))

    def test_one_package_half_done_beside_one_that_is_whole(self):
        self.cut_off("package start")
        self.assert_applies()
        put(self.root, f"{STATE}/installing", f"{EXPORTER}\npython3-pynvml\n")
        self.set(packages={**self.get("packages"), EXPORTER: "half-configured"})
        self.assert_finishes()
        self.assertIn(f"removed again what this script installed ({EXPORTER})", self.record())
        self.assertNotIn("left of them", self.record())

    def test_the_owners_exporter_after_a_cut_off_run(self):
        put(self.root, f"{STATE}/installing", f"{EXPORTER}\n")
        packaged_files(self.root)
        self.set(packages={**self.get("packages"), EXPORTER: "installed"})
        result = self.apply()
        self.assertEqual(result.returncode, REFUSED)
        self.assertIn(f"{NODE_DEFAULTS}: exists with other content", result.stdout)
        self.assertEqual(self.get("packages")[EXPORTER], "installed")

    def test_work_directories_of_killed_runs_are_removed(self):
        self.cut_off("download")
        parent = self.root / "var/tmp"
        self.assertEqual(len(list(parent.iterdir())), 1)
        others = ["snucse-retrofit.short", "snucse-retrofit.0123456789x", "other.0123456789"]
        for name in others:
            (parent / name).mkdir()
        put(self.root, "/home/ubuntu/own", "")
        (parent / "snucse-retrofit.abcdefghij").symlink_to(self.root / "home/ubuntu")
        put(self.root, "/var/tmp/snucse-retrofit.ABCDEFGHIJ", "a file")
        # without root no directory of somebody else's can be made: stat says it of this one
        (parent / "snucse-retrofit.someoneels").mkdir()
        (self.bin / "stat").unlink()
        put(self.bin, "stat", '#!/bin/sh\nfor path; do :; done\n[ "${path##*.}" != someoneels ] || { echo 4711; exit; }\n'
            'exec /usr/bin/stat "$@"\n', 0o755)
        self.run_script("check")
        self.assertEqual(len(list(parent.iterdir())), 7)
        self.assert_finishes()
        self.assertEqual(sorted(p.name for p in parent.iterdir()),
                         sorted([*others, "snucse-retrofit.abcdefghij", "snucse-retrofit.ABCDEFGHIJ", "snucse-retrofit.someoneels"]))
        self.assertTrue(self.there("/home/ubuntu/own"))

    def test_in_the_middle_of_the_files(self):
        before = self.snapshot()
        for path in ("/etc/snucse-cloud/metrics-policy.txt", VMAGENT_UNIT, "/etc/zsh/zprofile"):
            with self.subTest(path=path):
                (self.bin / "mv-fails").write_text(f"{self.root}{path}")
                result = self.apply()
                self.assert_undone(result, "installing files")
                self.assertRegex(self.record(), r"failed: line \d+, status 1: bash .*install-guest.sh")
                self.assertIn("\nprograms said: mv: refused|\n", result.stdout)
                self.assert_as_before(before)
        (self.bin / "mv-fails").unlink()
        self.assert_finishes()

    def test_what_undoes_a_run_does_not_read_the_sessions_input(self):
        """A command that fails by itself ends the run in the middle of a function: run_script looks at the input."""
        before = self.snapshot()
        # the comparison of the settings after the installation fails, and dpkg is called to undo it
        self.set(postinst={EXPORTER: ["true", f'echo "# more" >>"$ROOT{NODE_DEFAULTS}"']})
        self.assert_undone(self.apply(), self.INSTALLING)
        self.assertEqual(self.purged(), set(PACKAGE_FILES))
        self.assert_as_before(before)

    def test_at_enabling(self):
        before = self.snapshot()
        self.set(enable_fails=["snucse-metrics-token.service"])
        self.assert_undone(self.apply(), "installing files")
        self.assert_as_before(before)
        self.set(enable_fails=[])
        self.assert_finishes()

    def test_what_was_owed_before_is_still_owed_after_it_is_undone(self):
        self.assert_applies()
        put(self.root, f"{STATE}/pending", "gpu-processes\n")
        self.set(enabled={**self.get("enabled"), "vmagent.service": "disabled"}, enable_fails=["vmagent.service"])
        self.assertEqual(self.apply("Another text").returncode, STOPPED)
        self.assertEqual(self.text(f"{STATE}/pending"), "gpu-processes\n")

    def test_signals_while_it_undoes(self):
        more = [["stop", signal.SIGTERM], ["purge", signal.SIGINT], ["daemon-reload", signal.SIGTERM]]
        for name, change in (
            ("after a signal", {"signals": [["daemon-reload", signal.SIGTERM], *more]}),
            ("after a failure", {"enable_fails": ["gpu-processes.service"], "signals": more}),
        ):
            with self.subTest(name=name):
                self.setUp()
                before = self.snapshot()
                self.set(**change)
                result = self.apply()
                self.assertEqual(self.get("signals"), [])
                self.assert_undone(result, "installing files")
                self.assert_as_before(before)
                self.set(enable_fails=[])
                self.assert_finishes()

    def test_signals_while_a_service_gets_its_old_files_back(self):
        self.set(breaks={"vmagent.service": [VMAGENT_UNIT, "suppressScrapeErrors", 9, 10]},
                 signals=[["reset-failed", signal.SIGTERM]])
        self.assertEqual(self.apply().returncode, STOPPED)
        self.assertEqual(self.get("signals"), [])
        self.assertTrue(self.active("vmagent"))
        self.assertIn("the old ones are back, and it runs again", self.record())

    def test_a_service_that_does_not_run_with_the_new_files_gets_the_old_ones_back(self):
        # shows itself at once, and only after the pause before a start anew
        for unit, path, text, seconds in (
            ("vmagent", VMAGENT_UNIT, "suppressScrapeErrors", 0),
            ("vmagent", VMAGENT_UNIT, "suppressScrapeErrors", 9),
            ("nvidia-dcgm-exporter", "/etc/dcgm-exporter/counters.csv", "DCGM", 30),
        ):
            with self.subTest(unit=unit, seconds=seconds):
                self.setUp()
                old = self.text(path) if self.there(path) else None
                self.set(breaks={f"{unit}.service": [path, text, seconds, 10]})
                if old is None:
                    self.set(breaks={f"{unit}.service": ["/etc/systemd/system/nvidia-dcgm-exporter.service.d/snucse-cloud.conf", "counters", seconds, 10]})
                    put(self.root, "/etc/systemd/system/nvidia-dcgm-exporter.service.d/snucse-cloud.conf", "")
                    sum_ = hashlib.sha256(b"").hexdigest()
                    put(self.root, f"{STATE}/files", f"{sum_}  /etc/systemd/system/nvidia-dcgm-exporter.service.d/snucse-cloud.conf\n")
                result = self.apply()
                self.assertEqual(result.returncode, STOPPED, result.stdout)
                self.assertEqual(self.text(path) if self.there(path) else None, old)
                self.assertTrue(self.active(unit))
                self.assertIn(f"{unit} did not run with the new files (activating, result exit-code, last words: "
                              "its last line ): the old ones are back, and it runs again", self.record())
                last = self.record().splitlines()[-1]
                self.assertIn(f"apply: stopped at the restart of {unit}; the files are in place; still to restart: ", last)
                self.assertIn(unit, last.split("still to restart: ")[1].split())
                self.assertTrue(self.active("vmagent"))
                self.set(breaks={})
                self.assert_finishes()

    def test_the_settings_go_back_with_the_files(self):
        self.set(breaks={"vmagent.service": [SETTINGS, "bearerTokenFile", 9, 10]},
                 token_step={SETTINGS: TOKEN_SETTINGS, "/etc/vmagent/remote-write-token": "t"})
        self.assertEqual(self.apply().returncode, STOPPED)
        self.assertEqual(self.text(SETTINGS), OLD_SETTINGS)
        self.assertEqual(self.text(VMAGENT_UNIT), OLD_UNIT)
        self.assertTrue(self.active("vmagent"))

    def test_a_service_that_stays_down_is_told(self):
        self.set(breaks={"vmagent.service": [VMAGENT_UNIT, "vmagent", 3, 10]})
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertIn("vmagent IS DOWN. It did not run with the new files (activating, result exit-code", result.stdout)
        self.assertEqual(self.text(VMAGENT_UNIT), OLD_UNIT)

    def owed(self):
        """An instance on which only vmagent's restart is owed, and nobody has its old files."""
        self.assert_applies()
        put(self.root, f"{STATE}/pending", "vmagent\n")

    def test_no_word_of_new_files_when_none_changed(self):
        self.owed()
        self.set(breaks={"vmagent.service": [VMAGENT_UNIT, "vmagent", 3, 10]})
        result = self.apply()
        self.assertEqual(result.returncode, STOPPED)
        self.assertIn("vmagent IS DOWN. No file of it changed", result.stdout)
        self.assertNotIn("new files", result.stdout)

    def test_a_service_that_was_down_before(self):
        self.owed()
        self.set(breaks={"vmagent.service": [VMAGENT_UNIT, "vmagent", 3, 10]}, units={})
        result = self.apply()
        self.assertIn("vmagent does not run (activating", result.stdout)
        self.assertIn("it was not running before either: inactive", result.stdout)

    def test_a_new_exporter_that_does_not_run(self):
        for pause in (10, 0):  # with none, it is seen running whenever somebody looks
            with self.subTest(pause=pause):
                self.setUp()
                self.set(breaks={f"{EXPORTER}.service": [NODE_DEFAULTS, "9100", 3, pause]})
                result = self.apply()
                self.assertEqual(result.returncode, STOPPED)
                self.assertIn(f"{EXPORTER}, new here, does not run", result.stdout)
                self.assertIn("apply: stopped at the restart of prometheus-node-exporter", result.stdout)
                self.assertFalse(self.active(EXPORTER))
                self.assertEqual(self.get("enabled")[f"{EXPORTER}.service"], "disabled")
                self.assertTrue(self.active("vmagent"))
                self.set(breaks={})
                self.assert_finishes()

    def test_how_long_each_service_is_watched(self):
        self.assert_applies()
        started = None
        watched = {}
        for call in self.get("calls"):
            if call[:2] == ["systemctl", "restart"]:
                started = call[2].removesuffix(".service")
                watched[started] = 0
            elif call[0] == "sleep":
                watched[started] += int(call[1])
        del watched["snucse-metrics-token"]
        self.assertEqual(watched, {EXPORTER: 10, "nvidia-dcgm-exporter": 45, "gpu-processes": 10, "vmagent": 15})

    def test_killed_before_the_restarts(self):
        self.killed = True
        self.set(signals=[["restart", signal.SIGKILL]])
        self.assertEqual(self.apply().returncode, -signal.SIGKILL)
        result = self.run_script("check")
        self.assertEqual(result.returncode, CHANGES)
        self.assertEqual(result.stdout.count("service  restart"), 4)
        # the old files are still known
        self.set(breaks={"vmagent.service": [VMAGENT_UNIT, "suppressScrapeErrors", 9, 10]})
        self.assertEqual(self.apply().returncode, STOPPED)
        self.assertEqual(self.systemctl("restart"), [*RESTARTS, "vmagent"])
        self.assertEqual(self.text(VMAGENT_UNIT), OLD_UNIT)
        self.assertTrue(self.active("vmagent"))
        self.set(breaks={})
        self.assert_finishes()

    def test_nobody_reads_the_output_any_more(self):
        self.script_file.write_text(self.script)
        for change, last in (({}, "apply: done\n"), ({"postinst": {EXPORTER: ["true", "false"]}}, "dpkg's logs\n")):
            with self.subTest(change=change):
                self.setUp()
                self.script_file.write_text(self.script)
                self.set(**change)
                reader, writer = os.pipe()
                os.close(reader)
                subprocess.run(["bash", self.script_file, "apply", DISPLAY], stdin=subprocess.DEVNULL, stdout=writer, stderr=writer)
                os.close(writer)
                self.assertTrue(self.record().endswith(last), self.record())

    def test_a_file_in_part_does_nothing(self):
        before = self.snapshot()
        whole = self.script.encode()
        end = whole.rindex(b'main "$@"')
        for cut in [*range(0, end, end // 40), end, end + 2]:
            self.set(calls=[])
            self.script_file.write_bytes(whole[:cut])
            subprocess.run(["bash", self.script_file, "apply", DISPLAY], stdin=subprocess.DEVNULL, capture_output=True)
            self.assertEqual(self.get("calls"), [], cut)
        self.assertEqual(self.snapshot(), before)

    def test_the_lock_goes_with_the_end_of_the_run(self):
        """Also when the input stays open, as it does in a session that somebody keeps."""
        self.script_file.write_text(self.script)
        with subprocess.Popen(["bash", self.script_file, "apply", DISPLAY], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as process:
            self.assertEqual(process.wait(timeout=60), DONE)
            with (self.root / "usr/local/bin/vmagent").open() as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


class DeliveryTest(InstanceTest):
    """How the made file gets to an instance and runs there."""

    def setUp(self):
        super().setUp()
        self.script_file.write_text(self.script)
        self.sum = hashlib.sha256(self.script.encode()).hexdigest()
        self.local = Path(tempfile.mkdtemp(dir=self.root.parent))
        self.temporary = Path(tempfile.mkdtemp(dir=self.root.parent))
        # ssh gives one line to the user's shell there
        put(self.local, "ssh", f"""#!/bin/sh
printf '%s\\n' "$@" >>"{self.local}/arguments"
for line; do :; done
[ ! -e "{self.local}/first-bytes-are-lost" ] || head -c 100 >/dev/null
TMPDIR={self.temporary} exec ${{REMOTE_SHELL:-sh}} -c "$line"
""", 0o755)
        put(self.local, "sudo", f"""#!/bin/sh
printf '%s\\n' "$@" >>"{self.local}/sudo-arguments"
[ "$1" = -n ] && shift || exit 99
[ ! -e "{self.local}/sudo-asks" ] || exit 1
exec "$@"
""", 0o755)
        self.environment = {**os.environ, "PATH": f"{self.local}:{os.environ['PATH']}"}

    def tearDown(self):
        super().tearDown()
        self.assertEqual(list(self.temporary.iterdir()), [])

    def run_on_instance(self, *arguments, sum_=None, **environment):
        return subprocess.run(
            [ROOT / "retrofit/run.sh", self.script_file, sum_ or self.sum, *arguments, "--", "-p", "22", "user@instance"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, env={**self.environment, **environment})

    def test_one_connection_and_the_scripts_own_status(self):
        result = self.run_on_instance("check")
        self.assertEqual(result.returncode, CHANGES, result.stdout + result.stderr)
        arguments = (self.local / "arguments").read_text().split("\n")
        self.assertEqual(arguments[:6], ["-T", "-o", "ConnectionAttempts=1", "-p", "22", "user@instance"])
        self.assertEqual(arguments.count("user@instance"), 1)
        self.assertEqual(self.run_on_instance("apply", DISPLAY).returncode, DONE)
        self.assertEqual(self.text("/etc/snucse-cloud/image"), DISPLAY + "\n")
        self.assertEqual(self.run_on_instance("apply", "").returncode, WRONG_USE)
        self.set(audit="broken\n")
        self.assertEqual(self.run_on_instance("apply", "Other").returncode, REFUSED)

    def test_the_text_arrives_as_it_is_in_every_shell(self):
        text = """it's "$HOME" `id` \\ 한글 (1)"""
        for shell in ("sh", "bash", "zsh", "fish"):
            if shutil.which(shell):
                with self.subTest(shell=shell):
                    self.assertEqual(self.run_on_instance("apply", text, REMOTE_SHELL=shell).returncode, DONE)
                    self.assertEqual(self.text("/etc/snucse-cloud/image"), text + "\n")

    def test_nothing_runs_of_a_file_that_did_not_arrive_whole(self):
        (self.local / "first-bytes-are-lost").touch()
        self.assertEqual(self.run_on_instance("check").returncode, NOT_WHOLE)
        self.assertFalse((self.local / "sudo-arguments").exists())

    def test_another_file_than_the_maker_made_is_not_sent(self):
        self.assertEqual(self.run_on_instance("check", sum_="0" * 64).returncode, NOT_WHOLE)
        self.assertFalse((self.local / "arguments").exists())

    def test_sudo_that_would_ask(self):
        (self.local / "sudo-asks").touch()
        self.assertEqual(self.run_on_instance("check").returncode, 1)
        self.assertEqual(self.get("calls"), [])

    def test_usage(self):
        for arguments in ((), (self.script_file, self.sum, "check"), (self.script_file, self.sum, "check", "--")):
            result = subprocess.run([ROOT / "retrofit/run.sh", *arguments], capture_output=True, text=True, env=self.environment)
            self.assertEqual(result.returncode, WRONG_USE)
            self.assertIn("usage: run.sh", result.stderr)

    def test_the_commands_that_the_maker_prints(self):
        for command in make.commands(self.script_file, self.sum):
            runner, _, by_hand = command.rstrip("\n").split("\n")
            for line, mode in ((runner, "runner"), (by_hand, "by hand")):
                with self.subTest(mode=mode, command=command):
                    line = line.replace("DESTINATION", "user@instance")
                    result = subprocess.run(["bash", "-c", line], capture_output=True, text=True, env=self.environment)
                    self.assertIn(result.returncode, (DONE, CHANGES), result.stdout + result.stderr)
                    self.assertIn("apply: " if " apply " in line else "check: ", result.stdout.splitlines()[-1])
        sent = (self.local / "arguments").read_text()
        self.assertEqual(sent.count("user@instance"), 4)

    def test_not_from_standard_input(self):
        for command in (["bash", "-s", "--"], ["bash", "/dev/stdin"]):
            with self.script_file.open() as stream:
                result = subprocess.run([*command, "apply", DISPLAY], stdin=stream, capture_output=True, text=True)
            self.assertEqual(result.returncode, WRONG_USE)
            self.assertIn("standard input", result.stderr)
            self.assertEqual(self.get("calls"), [])

    def test_no_carried_line_can_run(self):
        """What a shell would do that starts anywhere in the files that the script carries."""
        lines = self.script.split("\n")
        first = next(i for i, line in enumerate(lines) if line.startswith("#@ "))
        last = max(i for i, line in enumerate(lines) if line.startswith("#|"))
        self.assertGreater(last - first, 500)
        for line in lines[first:last + 1]:
            self.assertRegex(line, r"^#[@|]")


class MakerTest(unittest.TestCase):
    def checkout(self, body):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        put(Path(directory.name), "/argocd/atrium/cloudstack/sync.py",
            'import os\nos.environ["CLOUDSTACK_API_URL"], os.environ["CLOUDSTACK_API_KEY"], '
            f'os.environ["CLOUDSTACK_SECRET_KEY"]\ndef render_metrics_hook(url):\n{body}')
        return directory.name

    def make(self, checkout, url=URL):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "retrofit"
            result = subprocess.run(
                [sys.executable, ROOT / "retrofit/make.py", "--cd-manifests", checkout, "--url", url, "--output", output],
                capture_output=True, text=True,
            )
            return result, output.read_text() if output.exists() else None

    def embedded(self, script, name):
        """What the script's own unpack() makes of it."""
        with tempfile.TemporaryDirectory() as directory:
            whole = Path(directory) / "script"
            whole.write_text(script)
            function = re.search(r"^unpack\(\) .*?^}$", script, re.M | re.S).group()
            subprocess.run(["bash", "-c", f"{function}\nSELF={whole}; unpack {directory}/out"], check=True)
            return (Path(directory) / "out" / name).read_text()

    def test_carries_exactly_the_rendered_fragment(self):
        checkout = self.checkout(f"    return {FRAGMENT!r} + '# ' + url + '\\n'\n")
        result, script = self.make(checkout)
        self.assertEqual(result.returncode, 0, result.stderr)
        step = (ROOT / "retrofit/metrics-token").read_text()
        self.assertEqual(self.embedded(script, "metrics-token"), f"{step}{FRAGMENT}# {URL}\n")
        self.assertFalse((Path(checkout) / "argocd/atrium/cloudstack/__pycache__").exists())

    def test_carries_the_files_of_this_repository(self):
        _, script = self.make(self.checkout(f"    return {FRAGMENT!r}\n"))
        for name in ("install-guest.sh", "dcgm-counters.sh", *(f"guest/{path.name}" for path in GUEST.iterdir() if path.is_file())):
            self.assertEqual(self.embedded(script, name), (ROOT / name).read_text())
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)
        self.assertNotRegex(script, r"@[A-Z_]+@")

    def test_prints_the_checksum_and_names_the_file(self):
        result, script = self.make(self.checkout(f"    return {FRAGMENT!r}\n"))
        self.assertTrue(result.stdout.startswith(hashlib.sha256(script.encode()).hexdigest() + "  "))
        self.assertRegex(script, r"\nIDENTITY='cloudstack-image [^']+, cd-manifests of no known revision, made 20\d\d-[^']+Z'\n")
        self.assertIn(f"\nMETRICS_URL='{URL}'\n", script)

    def test_a_refused_url_or_checkout(self):
        for checkout in (self.checkout("    raise ValueError('refused')\n"), "/nowhere"):
            result, script = self.make(checkout)
            self.assertEqual((result.returncode, script), (1, None))
            self.assertIn("make.py: ", result.stderr)

    def test_the_older_builds_files(self):
        script = make.render(FRAGMENT, URL, IDENTITY)
        for sum_, path in (
            ("e466e1fb568a54bbfaba7e554333258c223649142d04534fb611587e17e138a7", "/etc/systemd/system/vmagent.service"),
            ("13f8a5b7486e2e765a417f47b44cd5931614d80eed8cda0d4c2310d2759e75bc", "/etc/vmagent/scrape.yml"),
        ):
            self.assertIn(f"{sum_}  {path}", script)

    def test_the_shipped_file_works_on_the_real_root_only(self):
        """The test seams are constants of the file, which neither the command line nor the environment reaches."""
        shipped = make.render(FRAGMENT, URL, IDENTITY)
        self.assertEqual(shipped.count(f"\n{make.SHIPPED}"), 1)
        tested = make.render(FRAGMENT, URL, IDENTITY, root="/r", path="/p")
        different = [pair for pair in zip(shipped.split("\n"), tested.split("\n"), strict=True) if pair[0] != pair[1]]
        self.assertEqual([old for old, _ in different], make.SHIPPED.split("\n")[:3])
        self.assertNotIn("root", subprocess.run(
            [sys.executable, ROOT / "retrofit/make.py", "--help"], capture_output=True, text=True).stdout.split("options:")[1])
        for options in ({"root": "/r"}, {"path": "/p"}):
            self.assertRaises(ValueError, make.render, FRAGMENT, URL, IDENTITY, **options)

    @unittest.skipIf(os.geteuid() == 0, "as root the script would look at this machine")
    def test_the_environment_does_not_reach_the_seams(self):
        with tempfile.NamedTemporaryFile("w") as shipped:
            shipped.write(make.render(FRAGMENT, URL, IDENTITY))
            shipped.flush()
            result = subprocess.run(
                ["bash", shipped.name, "check"], capture_output=True, text=True,
                env={"PATH": os.environ["PATH"], "ROOT": "/nowhere", "RUNTIME_PATH": "/nowhere"},
            )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (WRONG_USE, "", "run this as root\n"))

    CD_MANIFESTS = Path(os.environ.get("CD_MANIFESTS", ROOT.parent / "cd-manifests"))

    @unittest.skipUnless((CD_MANIFESTS / "argocd/atrium/cloudstack/sync.py").exists(), "no cd-manifests checkout")
    def test_with_the_real_checkout(self):
        fragment = make.render_fragment(self.CD_MANIFESTS, URL)
        self.assertIn(URL, fragment)
        result, script = self.make(self.CD_MANIFESTS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.embedded(script, "metrics-token").endswith(fragment))


class TokenStepTest(unittest.TestCase):
    def test_hands_cloud_inits_instance_id_to_the_fragment(self):
        with tempfile.TemporaryDirectory() as directory:
            step = Path(directory) / "step"
            step.write_text(((ROOT / "retrofit/metrics-token").read_text() + FRAGMENT)
                            .replace("/var/lib/cloud", directory))
            environment = {"PATH": os.environ["PATH"]}
            result = subprocess.run(["sh", step], capture_output=True, env=environment)
            self.assertEqual(result.returncode, 1)
            put(Path(directory), "/data/instance-id", "abc-123\n")
            result = subprocess.run(["sh", step], capture_output=True, env=environment)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((Path(directory) / "seen").read_text(), "abc-123 - $x\n")

    def test_the_unit(self):
        unit = (ROOT / "retrofit/snucse-metrics-token.service").read_text()
        for line in (
            "Documentation=file:/etc/snucse-cloud/metrics-policy.txt",
            "After=cloud-init-network.service",
            "Before=vmagent.service",
            "Type=oneshot",
            f"ExecStart={TOKEN_STEP}",
            "WantedBy=multi-user.target",
        ):
            self.assertIn(line + "\n", unit)

    def test_both_start_with_the_notice(self):
        self.assertTrue((ROOT / "retrofit/snucse-metrics-token.service").read_text().startswith(guest("notice")))
        self.assertTrue((ROOT / "retrofit/metrics-token").read_text().startswith("#!/bin/sh\n" + guest("notice")))


if __name__ == "__main__":
    unittest.main()
