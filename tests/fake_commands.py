#!/usr/bin/env python3
"""Stands in for the programs the retrofit calls, by the name it is called with. state.json beside it holds the
instance they act on; every call is added to its "calls"."""

import hashlib
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "state.json"
EXPORTER = "prometheus-node-exporter"
UNIT = f"{EXPORTER}.service"
NODE_UNIT = f"/usr/lib/systemd/system/{UNIT}"
# what a package's scripts put there, and take away again at its removal
LINKS = (f"etc/systemd/system/multi-user.target.wants/{UNIT}", f"etc/rc3.d/S01{EXPORTER}")
HELPER_STATE = f"var/lib/systemd/deb-systemd-helper-enabled/{UNIT}.dsh-also"
COMPILED = "usr/lib/python3/dist-packages/__pycache__/pynvml.cpython-314.pyc"
OWNERS_HOOKS = (
    "APT::Update", "APT::Install", "AptCli", "DPkg::Pre-Invoke", "DPkg::Post-Invoke", "DPkg::Pre-Install-Pkgs",
)
TOKEN_UNIT = "snucse-metrics-token.service"
state = json.loads(STATE.read_text())
root = Path(state["root"])
name, arguments = Path(sys.argv[0]).name, sys.argv[1:]
state["calls"].append([name, *arguments])
if sys.stdin.read():
    state["stdin_was_read"] = True


def leave(status=0, text=""):
    sys.stdout.write(text)
    STATE.write_text(json.dumps(state))
    sys.exit(status)


def signal_caller(when):
    """Sends the script that called us a signal, if the next of "signals" is for this moment."""
    if state["signals"] and state["signals"][0][0] == when:
        _, number = state["signals"].pop(0)
        STATE.write_text(json.dumps(state))
        os.kill(os.getppid(), number)
        if number == signal.SIGKILL:
            os._exit(1)  # all ends at once, as with the machine's power


def file(path):
    return root / path.lstrip("/")


def directory_of(path):
    """Makes the directories above the path, and remembers the new ones."""
    for parent in reversed(file(path).parents):
        if not parent.exists():
            parent.mkdir()
            state["directories"].append(str(parent))


def remove(path):
    """As dpkg and the scripts do it: the package's directories go when they are empty."""
    file(path).unlink(missing_ok=True)
    for parent in file(path).parents:
        if not parent.exists():
            continue
        if str(parent) not in state["directories"] or any(parent.iterdir()):
            break
        parent.rmdir()


def write(path, text, mode=0o644):
    directory_of(path)
    file(path).write_text(text)
    file(path).chmod(mode)


def pass_time(seconds):
    state["clock"] += seconds
    write("proc/uptime", f"{state['clock']}.00 1.00\n")


def appear(when):
    """Something of the owner's that begins at this moment: a file, or a process with its start."""
    if state["appears"] and state["appears"][0] == when:
        pass_time(1)
        _, path, text = state.pop("appears")
        state["appears"] = None
        write(path, text)
        if path.endswith("/comm"):
            write(path.removesuffix("comm") + "stat", f"1 (a (b) c) S {'0 ' * 18}{state['clock'] * 100} 0\n")


def read_units():
    """What systemd does at a reload: from then on it has the units whose files are there."""
    pass_time(1)
    found = file("etc/systemd/system").rglob("*")
    state["loaded"] = [str(path) for path in found if path.suffix in (".service", ".conf") and not path.is_symlink()]


def purge_with_helper(*paths):
    """deb-systemd-helper purge, by a maintainer script or by hand: it takes every empty directory along."""
    for path in paths:
        remove(path)
    for top in ("etc/systemd/system", "etc/systemd/user"):
        for path in sorted(file(top).glob("*"), reverse=True):
            if path.is_dir() and not any(path.iterdir()):
                path.rmdir()
    read_units()


def words():
    found, rest = [], iter(arguments)
    for argument in rest:
        if argument in ("-o", "-c"):
            next(rest)
        elif not argument.startswith("-"):
            found.append(argument)
    return found


def start(unit):
    """Starts the unit and, for the node exporter, keeps what the start reads. A unit of "breaks" fails some seconds
    after every start if the text is in the file now; systemd starts it anew after the unit's pause, for ever."""
    path, text, seconds, pause = state["breaks"].get(unit, (None, None, None, None))
    breaks = path and text in file(path).read_text()
    state["units"][unit] = {
        "skipped": unit in state["skipped"],
        "started": state["clock"],
        "fails_after": seconds if breaks else None,
        "pause": pause,
    }
    if unit == f"{EXPORTER}.service":
        drop_in = file(f"etc/systemd/system/{unit}.d/snucse-cloud.conf")
        defaults = file("etc/default/prometheus-node-exporter")
        state["exporter_starts"].append([
            defaults.read_text() if defaults.exists() else None,
            drop_in.read_text() if drop_in.exists() else None,
            file("run/prometheus-node-exporter").is_dir(),
        ])


def look(unit):
    """(ActiveState, NRestarts) at this moment."""
    found = state["units"].get(unit)
    if not found or found["skipped"]:
        return "inactive", 0
    if found["fails_after"] is None:
        return "active", 0
    passed, seconds = state["clock"] - found["started"], found["fails_after"]
    restarts, moment = divmod(passed, seconds + found["pause"])
    return "active" if moment < seconds else "activating", restarts


def half_done():
    return [p for p, status in state["packages"].items() if status not in ("installed", "config-files")]


if name == "sleep":
    appear("sleep")
    pass_time(int(arguments[0]))
    leave()

if name == "dpkg":
    if "--audit" in arguments:
        found = state["audit"] or "".join(f"{p} is {state['packages'][p]}\n" for p in half_done())
        leave(1 if found else 0, found)
    if "--verify" in arguments:
        leave(0, state["verify"])
    if "--triggers-only" in arguments:
        state["trigger_environment"] = [
            os.environ.get(key) for key in ("DEBIAN_FRONTEND", "NEEDRESTART_SUSPEND", "NEEDRESTART_MODE")]
        write("run/needrestart/unpacked", "")
        for package, status in state["packages"].items():
            if status.startswith("triggers-") and ("--pending" in arguments or package in arguments):
                state["packages"][package] = "half-configured" if state["trigger_fails"] else "installed"
        read_units()
        leave(1 if state["trigger_fails"] else 0, "dpkg: error processing package man-db (--triggers-only)\n")
    assert "--purge" in arguments
    signal_caller("purge")
    appear("purge")
    if state["dpkg_busy"]:
        state["dpkg_busy"] -= 1
        leave(2, "dpkg: error: dpkg frontend lock was locked by another process with pid 7\n")
    failed = ""
    for package in words():
        scripts = [f"var/lib/dpkg/info/{package}.{script}" for script in ("prerm", "postrm")]
        with_scripts = file(scripts[0]).exists()
        failed += f"dpkg: error processing package {package} (--purge):\n" if (
            with_scripts and package in state["prerm_fails"] or package in state["stays"]) else ""
        if with_scripts and package in state["prerm_fails"]:
            state["packages"][package] = "half-configured"
            failed += " " + state["prerm_words"].format(package) + "\n"
            continue
        if package in state["stays"]:
            failed += " unable to securely remove: Read-only file system\n"
            continue
        if with_scripts:
            remove(LINKS[1] if package == EXPORTER else COMPILED)
            if package == EXPORTER:
                purge_with_helper(LINKS[0], HELPER_STATE)
        for path in (*scripts, *state["package_files"][package]):
            remove(path)
        del state["packages"][package]
        if package == EXPORTER:
            state["enabled"].pop(UNIT, None)
    leave(1 if failed else 0, failed)

if name == "dpkg-query":
    if arguments[-1].startswith("-f"):
        leave(0, "".join(f"{status} ok {package}\n" for package, status in state["packages"].items()))
    package = arguments[-1]
    if "Version" in arguments[1]:
        leave(0, state["versions"].get(package, ""))
    if "Conffiles" in arguments[1]:
        text = state["package_files"][EXPORTER]["/etc/default/prometheus-node-exporter"]
        leave(0, f"\n /etc/default/prometheus-node-exporter {hashlib.md5(text.encode()).hexdigest()}\n")
    status = state["packages"].get(package)
    leave(0 if status else 1, status or "")

if name == "apt-get":
    command, *packages = words()
    configuration = Path(arguments[arguments.index("-c") + 1]).read_text()
    settings = dict(line.rstrip(";").split(" ", 1) for line in configuration.splitlines() if line.startswith("Dir::"))
    private = [settings[key].strip('"') for key in ("Dir::State::lists", "Dir::Cache")]
    # what apt leaves behind, and whom it calls, unless it is told otherwise
    log = settings.get("Dir::Log", "").strip('"').removeprefix(str(root)) or "var/log/apt/"
    write(f"{log}/history.log", "")
    state["hooks"] += [hook for hook in OWNERS_HOOKS if f"#clear {hook};" not in configuration]
    assert len(private) == 2 and all(path.startswith(f"{root}/var/tmp/") for path in private), private
    archives = Path(private[1]) / "archives"
    if command == "update":
        signal_caller("download")
        state["updated"] = state["network"]
        leave(0 if state["network"] else 100, "update\n")
    if "-s" in arguments:
        if not state["updated"]:
            leave(100, "E: Unable to locate package\n")
        lines = [
            f"Inst {p} (1.0 {state['origin']} [amd64])" for p in packages if p not in state["packages"]
        ]
        leave(0, "\n".join([*state["apt_also"], *lines]) + "\n")
    if "--download-only" in arguments:
        for package in packages:
            (archives / f"{package}_1.0_amd64.deb").touch()
        appear("download")
        leave(0 if state["downloads"] else 100, "download\n")
    assert "--no-download" in arguments
    assert all((archives / f"{package}_1.0_amd64.deb").exists() for package in packages)
    state["apt_environment"] = {
        key: os.environ.get(key) for key in ("DEBIAN_FRONTEND", "NEEDRESTART_SUSPEND", "NEEDRESTART_MODE")
    }
    if state["apt_fails"]:
        leave(100, "dpkg: error processing archive\n")
    if state["triggers"]:
        # man-db's, which dpkg processes at the end, also when a package failed
        state["packages"]["man-db"] = "triggers-pending"
        processed = "triggers-pending" if state["triggers"] == "stay" else "installed"
    write("run/needrestart/unpacked", "")
    for package in packages:
        state["packages"][package] = "unpacked"
        for script in ("prerm", "postrm"):
            write(f"var/lib/dpkg/info/{package}.{script}", "")
        signal_caller("unpacked")
        for path, text in state["package_files"][package].items():
            if not path.startswith("/etc/"):
                write(path, text)
    for package in packages:
        for path, text in state["package_files"][package].items():
            if path.startswith("/etc/"):
                # dpkg's way with a conffile that is there before its package: with confold it keeps the file and
                # leaves its own beside it, and without it asks, which fails without an answer
                if file(path).exists():
                    if "--force-confold" not in configuration:
                        leave(100, "end of file on stdin at conffile prompt\n")
                    path += ".dpkg-dist"
                write(path, text)
        state["packages"][package] = "half-configured"
        # the maintainer's step, which can fail before or after the package has started its service
        before, after = state["postinst"].get(package, ("true", "true"))
        environment = {**os.environ, "ROOT": str(root)}
        if subprocess.run(["/bin/sh", "-c", before], env=environment).returncode:
            state["packages"].update({"man-db": processed} if state["triggers"] else {})
            leave(100, "dpkg: error processing package\n")
        if package == EXPORTER:
            purge_with_helper()  # of units that older versions of the package had
            for link in LINKS:
                directory_of(link)
                file(link).symlink_to(NODE_UNIT)
            write(HELPER_STATE, "")
            state["enabled"][UNIT] = "enabled"
            read_units()
            start(UNIT)
            signal_caller("package start")
            appear("package start")
            if file("foreign-trigger").exists():
                file("foreign-trigger").unlink()
                state["packages"]["systemd"] = "triggers-pending"
        else:
            write(COMPILED, "")
        if subprocess.run(["/bin/sh", "-c", after], env=environment).returncode:
            state["packages"].update({"man-db": processed} if state["triggers"] else {})
            leave(100, "dpkg: error processing package\n")
        state["packages"][package] = "installed"
    signal_caller("triggers")
    state["packages"].update({"man-db": "installed"} if state["triggers"] else {})
    leave(0, "installed\n")

if name == "deb-systemd-helper":
    if not os.environ.get("DPKG_MAINTSCRIPT_PACKAGE"):
        leave(1, "deb-systemd-helper was not called from dpkg. Exiting.\n")
    purge_with_helper(LINKS[0], HELPER_STATE)

if name == "update-rc.d" and arguments[1] == "remove":
    remove(LINKS[1])

if name == "dpkg-deb":
    package = Path(arguments[-1]).name.split("_")[0]
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
        for path, text in state["package_files"][package].items():
            member = tarfile.TarInfo("." + path)
            member.size = len(text.encode())
            archive.addfile(member, io.BytesIO(text.encode()))
    leave()

if name == "systemctl":
    verb, unit = arguments[0], arguments[-1]
    signal_caller(verb)
    appear(verb)
    if verb == "is-enabled":
        value = state["enabled"].get(unit, "not-found")
        leave(0 if value == "enabled" else 1, value + "\n")
    if verb == "is-active":
        value = look(unit)[0]
        leave(0 if value == "active" else 3, value + "\n")
    if verb == "enable":
        if unit in state["enable_fails"]:
            leave(1, "no\n")
        state["enabled"][unit] = "enabled"
    if verb in ("enable", "disable", "daemon-reload"):
        read_units()
    if verb == "disable":
        state["enabled"][unit] = "disabled"
        if "--now" in arguments:
            state["units"].pop(unit, None)
    if verb == "stop":
        state["units"].pop(unit, None)
    if verb == "restart" and unit == TOKEN_UNIT:
        if state["token_step_fails"]:
            leave(1)
        for path, text in state["token_step"].items():
            write(path, text, 0o600)
    elif verb == "restart":
        start(unit)
    if verb == "show":
        active, restarts = look(unit)
        result = "exec-condition" if active == "inactive" else "exit-code" if active == "activating" else "success"
        values = {"ActiveState": active, "NRestarts": restarts, "Result": result, "ConditionResult": "yes"}
        # in systemd's order, not in the order they are asked for
        leave(0, "".join(f"{key}={values[key]}\n" for key in sorted(values)))
    leave()

if name == "df":
    path = arguments[-1].removeprefix(str(root)) or "/"
    free = state["free"].get(path, 10_000) * 1024
    leave(0, f"Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda1 1 1 {free} 1% /\n")

if name == "getent":
    entries = file(f"etc/{arguments[0]}").read_text().splitlines()
    found = [line for line in entries if line.split(":")[0] == arguments[1]]
    leave(0 if found else 2, "".join(f"{line}\n" for line in found))

if name == "ss":
    leave(0, state["listening"])

if name == "systemd-tmpfiles":
    file("run/prometheus-node-exporter").mkdir(parents=True, exist_ok=True)

if name in state["answers"]:  # nvidia-smi and the container runtimes' clients
    status, text = state["answers"][name]
    leave(status, text)
leave()
