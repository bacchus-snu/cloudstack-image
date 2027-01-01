"""A directory that holds the packaged files the installer reads, as the packages ship them."""

DEFAULT_COUNTERS = (
    "# Format,,\n"
    "DCGM_FI_PROF_DRAM_ACTIVE, gauge, x\n"
    "# DCGM_FI_PROF_SM_ACTIVE,          gauge, a\n"
    "# DCGM_FI_PROF_SM_OCCUPANCY,       gauge, b\n"
    "# DCGM_FI_PROF_PIPE_FP64_ACTIVE,   gauge, c\n"
)
DCGM_UNIT = "/usr/lib/systemd/system/nvidia-dcgm-exporter.service"
NODE_UNIT = "/usr/lib/systemd/system/prometheus-node-exporter.service"
DCGM_UNIT_TEXT = (
    "[Service]\nExecStart=/usr/bin/dcgm-exporter -f /etc/dcgm-exporter/default-counters.csv\n"
)
NODE_UNIT_TEXT = "[Service]\nEnvironmentFile=/etc/default/prometheus-node-exporter\nExecStart=/usr/bin/prometheus-node-exporter $ARGS\n"
ZPROFILE_TEXT = "# /etc/zsh/zprofile: system-wide .zprofile file for zsh(1).\n"


def put(root, path, text, mode=0o644):
    target = root / path.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    target.chmod(mode)
    return target


def packaged_files(root, node=True, zsh=True):
    put(root, DCGM_UNIT, DCGM_UNIT_TEXT)
    put(root, "/etc/dcgm-exporter/default-counters.csv", DEFAULT_COUNTERS)
    if node:
        put(root, NODE_UNIT, NODE_UNIT_TEXT)
        put(root, "/etc/default/prometheus-node-exporter", 'ARGS=""\n')
    if zsh:
        put(root, "/etc/zsh/zprofile", ZPROFILE_TEXT)


def snapshot(root):
    """{path: (kind, mode, modification time, content)} of everything under root."""
    found = {}
    for path in sorted(root.rglob("*")):
        status = path.lstat()
        if path.is_symlink():
            content = str(path.readlink())
        else:
            content = path.read_bytes() if path.is_file() else None
        found["/" + str(path.relative_to(root))] = (
            status.st_mode,
            status.st_mtime_ns,
            content,
        )
    return found
