"""A stopped cloud mount must not become a silent local upload destination."""

import errno
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudmarks.model import ConfigurationError, StorageError
from cloudmarks.startup import guard_mountpoint, release_dead_mount, run
from cloudmarks.units import UPLOAD_DEVICE


class MountGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cm-startup-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "view"
        self.root.mkdir(mode=0o700)
        self.addCleanup(lambda: self.root.chmod(0o700) if self.root.exists() else None)

    def test_stopped_directory_rejects_accidental_writes_and_can_be_prepared(self):
        guard_mountpoint(self.root, prepare=False)
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o500)
        if os.getuid() != 0:
            with self.assertRaises(PermissionError):
                (self.root / "accidental.txt").write_text("pending")
        guard_mountpoint(self.root, prepare=True)
        (self.root / "intentional.txt").write_text("pending")
        self.assertEqual((self.root / "intentional.txt").read_text(), "pending")

    def test_pending_files_refuse_startup_without_hiding_or_modifying_them(self):
        pending = self.root / "pending.txt"
        pending.write_bytes(b"User file awaiting upload")
        guard_mountpoint(self.root, prepare=False)
        with self.assertRaises(StorageError):
            guard_mountpoint(self.root, prepare=True)
        self.assertEqual(pending.read_bytes(), b"User file awaiting upload")
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o500)

    def test_protection_skips_busy_mount_and_prepare_refuses_it(self):
        with patch("cloudmarks.startup.mounted_view", return_value={"type": "fuse.rclone"}):
            result = guard_mountpoint(self.root, prepare=False)
            self.assertTrue(result["mounted"])
            self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o700)
            with self.assertRaises(StorageError):
                guard_mountpoint(self.root, prepare=True)

    def test_symlink_and_shared_mountpoints_are_rejected(self):
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OSError):
            guard_mountpoint(alias, prepare=True)
        self.root.chmod(0o755)
        with self.assertRaises(StorageError):
            guard_mountpoint(self.root, prepare=True)

    def test_fixture_and_mismatched_profiles_cannot_change_mountpoints(self):
        with self.assertRaises(ConfigurationError):
            run({"mode": "fixture"}, "offline", "prepare")
        settings = {"mode": "onedrive", "core_config": "unused", "visible_root": str(self.root)}
        with patch("cloudmarks.startup.load_offline", return_value=(None, {"visible_root": "/other"})):
            with self.assertRaises(ConfigurationError):
                run(settings, "offline", "prepare")


class DeadMountTests(unittest.TestCase):
    """A mount whose rclone died must not block the service from restarting."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cm-dead-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "upload"
        self.root.mkdir(mode=0o700)
        self.addCleanup(lambda: self.root.chmod(0o700) if self.root.exists() else None)
        self.mounted = {"id": "7", "type": "fuse.rclone", "source": UPLOAD_DEVICE, "options": {"rw"}}
        self.calls = []
        self.detach_on = ("-u",)
        real_lstat = os.lstat

        def lstat(path, *args, **kwargs):
            if self.mounted and self.dead and Path(path) == self.root:
                raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")
            return real_lstat(path, *args, **kwargs)

        self.dead = True
        for target, replacement in (
            ("cloudmarks.startup.mounted_view", lambda settings: self.mounted),
            ("cloudmarks.startup.os.lstat", lstat),
        ):
            patcher = patch(target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def unmount(self, argv, **options):
        self.calls.append(argv)
        self.assertEqual(options.get("timeout"), 10)
        if tuple(argv[1:-1]) == self.detach_on:
            self.mounted = None

    def test_dead_own_mount_is_detached_and_the_service_can_prepare(self):
        self.assertTrue(release_dead_mount(self.root, UPLOAD_DEVICE, run=self.unmount))
        self.assertEqual(self.calls, [["fusermount3", "-u", str(self.root)]])
        self.assertEqual(
            guard_mountpoint(self.root, prepare=True, source=UPLOAD_DEVICE),
            {"mounted": False, "protected": False},
        )

    def test_guard_releases_before_it_inspects_the_mountpoint(self):
        with patch("cloudmarks.startup.subprocess.run", self.unmount):
            result = guard_mountpoint(self.root, prepare=False, source=UPLOAD_DEVICE)
        self.assertEqual(result, {"mounted": False, "protected": True})
        self.assertEqual(stat.S_IMODE(self.root.stat().st_mode), 0o500)

    def test_busy_dead_mount_falls_back_to_a_lazy_detach(self):
        self.detach_on = ("-u", "-z")
        self.assertTrue(release_dead_mount(self.root, UPLOAD_DEVICE, run=self.unmount))
        self.assertEqual([call[1:-1] for call in self.calls], [["-u"], ["-u", "-z"]])

    def test_live_or_foreign_mounts_are_never_unmounted(self):
        self.dead = False
        self.assertFalse(release_dead_mount(self.root, UPLOAD_DEVICE, run=self.unmount))
        with self.assertRaises(StorageError):
            guard_mountpoint(self.root, prepare=True, source=UPLOAD_DEVICE)
        self.dead = True
        for other in ({"source": "someone-else"}, {"type": "fuse.sshfs"}):
            with self.subTest(other=other):
                self.mounted = {**self.mounted, **other}
                self.assertFalse(release_dead_mount(self.root, UPLOAD_DEVICE, run=self.unmount))
                self.mounted = {"id": "7", "type": "fuse.rclone", "source": UPLOAD_DEVICE, "options": {"rw"}}
        self.assertEqual(self.calls, [])

    def test_a_dead_mount_that_cannot_be_detached_is_reported(self):
        self.detach_on = None
        with self.assertRaises(StorageError):
            release_dead_mount(self.root, UPLOAD_DEVICE, run=self.unmount)
        self.assertEqual(len(self.calls), 2)

    def test_services_name_their_own_device(self):
        settings = {
            "mode": "onedrive",
            "version": 4,
            "core_config": "unused",
            "visible_root": "/view",
            "upload_root": "/upload",
        }
        with (
            patch("cloudmarks.startup.load_offline", return_value=("config", {"visible_root": "/view"})),
            patch("cloudmarks.view.device_name", return_value="cloudmarks-0123"),
            patch("cloudmarks.startup.guard_mountpoint") as guard,
        ):
            run(settings, "upload", "prepare")
            run(settings, "offline", "protect")
        self.assertEqual(
            [(call.args, call.kwargs) for call in guard.call_args_list],
            [
                (("/upload",), {"prepare": True, "source": UPLOAD_DEVICE}),
                (("/view",), {"prepare": False, "source": "cloudmarks-0123"}),
            ],
        )
