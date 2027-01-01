#!/usr/bin/env python3
"""Makes the one file that brings an instance of an older GPU image to the collection of the new one.

usage: retrofit/make.py --cd-manifests CHECKOUT --url REMOTE_WRITE_URL --output FILE

Prints the file's SHA-256 and how to run it on an instance, for one that it checks and for one that it changes.
"""

import argparse
import hashlib
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPOSITORY = HERE.parent
# what the older builds wrote, by its place in the image
OLD_FILES = {
    "/etc/systemd/system/vmagent.service": HERE / "old/vmagent.service",
    "/etc/vmagent/scrape.yml": HERE / "old/scrape.yml",
}
FILES_MARK = "# @FILES@\n"
SHIPPED = (
    "ROOT=\nPATH=/usr/sbin:/usr/bin:/sbin:/bin\n"
    "RUNTIME_PATH=/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/sbin:/usr/local/bin:/snap/bin\n"
)


def render_fragment(checkout, url):
    """The boot hook fragment as the checkout's sync.py renders it for the URL."""
    directory = Path(checkout).resolve() / "argocd/atrium/cloudstack"
    if not (directory / "sync.py").is_file():
        raise ValueError(f"{directory} has no sync.py")
    # sync.py asks for these when it is imported and uses none of them here
    settings = {name: "unused" for name in ("CLOUDSTACK_API_URL", "CLOUDSTACK_API_KEY", "CLOUDSTACK_SECRET_KEY")}
    result = subprocess.run(
        [sys.executable, "-B", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import sync; "
         "sys.stdout.buffer.write(sync.render_metrics_hook(sys.argv[2]).encode())", str(directory), url],
        env={**os.environ, **settings}, capture_output=True,
    )
    if result.returncode:
        raise ValueError("sync.py does not render the fragment: " + result.stderr.decode().strip().split("\n")[-1])
    return result.stdout.decode()


def carried(path, text):
    """The file as comments, which the script's unpack() reads back."""
    if not text.endswith("\n") or "\0" in text or "\r" in text:
        raise ValueError(f"{path} cannot be carried as text")
    return f"#@ {path}\n" + "".join(f"#|{line}\n" for line in text[:-1].split("\n"))


def revision(directory):
    """The commit of the directory's repository and whether there is more than that commit."""
    result = subprocess.run(
        ["git", "-C", str(directory), "describe", "--always", "--abbrev=12", "--dirty=+changes", "--exclude=*"],
        capture_output=True, text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else "of no known revision"


def identity(checkout):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"cloudstack-image {revision(REPOSITORY)}, cd-manifests {revision(checkout)}, made {now}"


def once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"{old!r} must be in the template once")
    return text.replace(old, new)


def render(fragment, url, identity, root="", path=None):
    """The script. root and path are for the tests alone: the command line has no way to give them."""
    files = {
        "install-guest.sh": (REPOSITORY / "install-guest.sh").read_text(),
        "dcgm-counters.sh": (REPOSITORY / "dcgm-counters.sh").read_text(),
        **{f"guest/{file.name}": file.read_text() for file in sorted((REPOSITORY / "guest").iterdir()) if file.is_file()},
        "metrics-token": (HERE / "metrics-token").read_text() + fragment,
        "snucse-metrics-token.service": (HERE / "snucse-metrics-token.service").read_text(),
    }
    old = "\n".join(f"{hashlib.sha256(file.read_bytes()).hexdigest()}  {place}" for place, file in OLD_FILES.items())
    script = (HERE / "retrofit.sh").read_text()
    for name, value in (("OLD_FILES", old), ("IDENTITY", identity), ("METRICS_URL", url)):
        if "'" in value:
            raise ValueError(f"a quote in {value!r}")
        script = once(script, f"{name}='@{name}@'", f"{name}='{value}'")
    if root or path:
        if not (root and path):
            raise ValueError("a test needs a root and a command path")
        script = once(script, SHIPPED, f"ROOT='{root}'\nPATH='{path}'\nRUNTIME_PATH='{path}'\n")
    return once(script, FILES_MARK, "".join(carried(name, text) for name, text in files.items()))


def commands(file, checksum):
    """How to run the file, by the runner and without it. DESTINATION and 'DISPLAY TEXT' are the reader's to fill in."""
    lines = (HERE / "deliver.sh").read_text().splitlines()
    deliver = " ".join(line for line in lines if not line.startswith("#")) + " "
    runner, file = shlex.quote(str(HERE / "run.sh")), shlex.quote(str(Path(file).resolve()))
    both = []
    for mode in ("check", "apply 'DISPLAY TEXT'"):
        remote = shlex.quote(f"sh -c '{deliver}' retrofit {checksum} {mode}")
        both.append(
            f"{runner} {file} {checksum} {mode} -- DESTINATION\n"
            f"or the same by hand:\n"
            f"ssh -T -o ConnectionAttempts=1 DESTINATION {remote} <{file}\n"
        )
    return both


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cd-manifests", required=True, metavar="CHECKOUT")
    parser.add_argument("--url", required=True, help="where vmagent sends the metrics")
    parser.add_argument("--output", required=True, metavar="FILE")
    arguments = parser.parse_args()
    try:
        fragment = render_fragment(arguments.cd_manifests, arguments.url)
        script = render(fragment, arguments.url, identity(arguments.cd_manifests))
    except ValueError as error:
        sys.exit(f"make.py: {error}")
    Path(arguments.output).write_text(script)
    checksum = hashlib.sha256(script.encode()).hexdigest()
    check, apply = commands(arguments.output, checksum)
    print(f"{checksum}  {arguments.output}\n\nTo see what would change:\n{check}\nTo change it:\n{apply}", end="")


if __name__ == "__main__":
    main()
