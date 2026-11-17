"""Guard service mountpoints without hiding or modifying pending local files."""

import errno
import os
import stat
import subprocess
from pathlib import Path

from .model import ConfigurationError, StorageError
from .offline_config import load_offline, mounted_view
from .paths import open_absolute_directory
from .telemetry import record
from .units import UPLOAD_DEVICE


def release_dead_mount(path, source, *, run=None):
    """Detach this service's own mount once its rclone is gone.

    A killed or crashed rclone leaves the kernel mount behind. Every access to
    it then fails with ENOTCONN, nothing is served or uploaded through it, and
    systemd does not run ExecStop for a main process that died. Without this
    step the guard would refuse every restart until someone unmounted by hand.

    Only an rclone mount with the expected device name that is proven
    disconnected is detached. A mount that still answers is never touched, so
    the "no forced unmount of a live view" rule is unchanged. The lazy form is
    used only after a normal unmount of the dead mount was refused as busy:
    handles into it already fail, so detaching loses nothing.
    """
    path = Path(path)
    current = mounted_view({"visible_root": str(path)})
    if not current or current.get("type") != "fuse.rclone" or current.get("source") != source:
        return False
    try:
        os.lstat(path)
        return False
    except OSError as error:
        if error.errno != errno.ENOTCONN:
            raise
    run = run or subprocess.run
    for flags in (("-u",), ("-u", "-z")):
        try:
            run(["fusermount3", *flags, str(path)], capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if not mounted_view({"visible_root": str(path)}):
            record("cli", "dead_mount_released")
            return True
    raise StorageError("A disconnected CloudMarks mount could not be detached; unmount it manually")


def guard_mountpoint(path, *, prepare, source=None):
    """Prepare an empty directory, or protect an unmounted one after stopping.

    FUSE requires a writable mountpoint at startup. Stop/failure protection makes
    the underlying directory read-only again. A file arriving during startup
    causes rclone's normal nonempty-mount check to refuse the mount; never use
    --allow-non-empty with this guard.

    With ``source`` (the service's own device name), a mount left behind by a
    dead rclone is detached first; see ``release_dead_mount``.
    """
    path = Path(path)
    if source is not None:
        release_dead_mount(path, source)
    fd = open_absolute_directory(path)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise StorageError("Mountpoint must be owned by this user and private")
        if mounted_view({"visible_root": str(path)}):
            if prepare:
                raise StorageError("Mountpoint is already in use; preserve the existing mount")
            # A busy normal unmount must not change permissions on the cloud.
            return {"mounted": True, "protected": False}
        if prepare and os.listdir(fd):
            raise StorageError("Mountpoint contains local files; preserve them before mounting")
        os.fchmod(fd, 0o700 if prepare else 0o500)
        return {"mounted": False, "protected": not prepare}
    finally:
        os.close(fd)


def run(settings, view, operation):
    if settings["mode"] != "onedrive":
        raise ConfigurationError("Mount guards require an explicit OneDrive profile")
    config, offline = load_offline(settings["core_config"])
    if settings["visible_root"] != offline["visible_root"]:
        raise ConfigurationError("Desktop and offline view roots disagree")
    if view == "upload" and settings.get("version") in (3, 4):
        root, source = settings["upload_root"], UPLOAD_DEVICE
    elif view == "offline":
        from .view import device_name

        root, source = settings["visible_root"], device_name(config)
    else:
        raise ConfigurationError("Upload guard requires automatic desktop settings")
    if operation not in ("prepare", "protect"):
        raise ConfigurationError("Unknown mount guard operation")
    return guard_mountpoint(root, prepare=operation == "prepare", source=source)
