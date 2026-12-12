"""
test_safe_io.py — Unit tests for the directory-pinned file I/O primitive.
"""

import errno
import os
import stat
import tempfile
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from empower_personal_dashboard import _safe_io
from empower_personal_dashboard._safe_io import PinnedDir


class TestPinnedDir(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def test_rejects_non_plain_file_names(self) -> None:
        with PinnedDir(self.root) as d:
            for bad in ("", ".", "..", "a/b", "nul\x00byte"):
                with self.subTest(name=bad):
                    with self.assertRaises(ValueError):
                        d.write_atomic(bad, lambda f: f.write("x"))
                    with self.assertRaises(ValueError):
                        d.open_text(bad)

    def test_rejects_relative_directory(self) -> None:
        with self.assertRaises(ValueError):
            PinnedDir("relative/dir")

    def test_regular_file_in_chain_is_refused(self) -> None:
        blocker = self.root / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaises(ValueError):
            PinnedDir(blocker / "child", create=True)

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_symlinked_component_is_refused(self) -> None:
        real = self.root / "real"
        real.mkdir()
        (self.root / "link").symlink_to(real, target_is_directory=True)
        with self.assertRaises(ValueError):
            PinnedDir(self.root / "link" / "child", create=True)
        self.assertFalse((real / "child").exists())

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_open_text_refuses_symlinked_leaf(self) -> None:
        secret = self.root / "secret.json"
        secret.write_text("{}", encoding="utf-8")
        (self.root / "session.json").symlink_to(secret)
        with PinnedDir(self.root) as d:
            with self.assertRaises(ValueError):
                d.open_text("session.json")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires mkfifo")
    def test_open_text_refuses_fifo_without_blocking(self) -> None:
        # A FIFO planted at the session path must not hang the reader.
        os.mkfifo(self.root / "session.json")
        outcome = {}

        def attempt() -> None:
            try:
                with PinnedDir(self.root) as d:
                    d.open_text("session.json")
                outcome["result"] = "opened"
            except ValueError:
                outcome["result"] = "refused"

        worker = threading.Thread(target=attempt, daemon=True)
        worker.start()
        worker.join(5)
        if worker.is_alive():
            # Unblock the stuck reader so the daemon thread can exit.
            fd = os.open(self.root / "session.json", os.O_WRONLY | os.O_NONBLOCK)
            os.close(fd)
            self.fail("open_text blocked on a FIFO")
        self.assertEqual(outcome.get("result"), "refused")

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_write_atomic_replaces_planted_symlink_without_following(self) -> None:
        outside = self.root / "outside.json"
        outside.write_text("UNTOUCHED", encoding="utf-8")
        (self.root / "export.json").symlink_to(outside)
        with PinnedDir(self.root) as d:
            d.write_atomic("export.json", lambda f: f.write("NEW"))
        self.assertFalse((self.root / "export.json").is_symlink())
        self.assertEqual((self.root / "export.json").read_text(encoding="utf-8"), "NEW")
        self.assertEqual(outside.read_text(encoding="utf-8"), "UNTOUCHED")

    def test_write_atomic_failure_keeps_target_and_removes_temp(self) -> None:
        target = self.root / "export.json"
        target.write_text("ORIGINAL", encoding="utf-8")

        def explode(f) -> None:
            f.write("PARTIAL")
            raise RuntimeError("serialization failed")

        with PinnedDir(self.root) as d:
            with self.assertRaises(RuntimeError):
                d.write_atomic("export.json", explode)
        self.assertEqual(target.read_text(encoding="utf-8"), "ORIGINAL")
        self.assertEqual([p.name for p in self.root.iterdir()], ["export.json"])

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_write_atomic_does_not_copy_special_mode_bits(self) -> None:
        # Only the rwx permission bits of an existing file carry over; setuid,
        # setgid and sticky bits are dropped. The mode handed to fchmod is checked
        # as well as the result, because a write clears setuid on most kernels
        # with or without the mask, and some platforms refuse these bits on files.
        target = self.root / "export.json"
        exercised = []
        for special in (stat.S_ISUID, stat.S_ISVTX):
            target.write_text("{}", encoding="utf-8")
            try:
                os.chmod(target, 0o644 | special)
            except OSError:
                continue  # this platform refuses the bit on a regular file
            if not os.stat(target).st_mode & special:
                continue  # filesystem silently dropped the bit
            exercised.append(special)
            with self.subTest(bit=oct(special)):
                with patch.object(_safe_io.os, "fchmod", wraps=os.fchmod) as fchmod:
                    with PinnedDir(self.root) as d:
                        d.write_atomic("export.json", lambda f: f.write("NEW"))
                self.assertEqual([call.args[1] for call in fchmod.call_args_list], [0o600])
                self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        self.assertTrue(exercised, "no special mode bit could be set, so the mask was never exercised")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_write_atomic_narrows_existing_group_readable_file_to_owner_only(self) -> None:
        target = self.root / "export.json"
        target.write_text("{}", encoding="utf-8")
        os.chmod(target, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)  # group-readable fixture
        with PinnedDir(self.root) as d:
            d.write_atomic("export.json", lambda f: f.write("NEW"))
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)

    def test_path_fallback_round_trip(self) -> None:
        original = _safe_io.DIR_FD_SUPPORTED
        _safe_io.DIR_FD_SUPPORTED = False
        try:
            with PinnedDir(self.root / "nested", create=True) as d:
                self.assertIsNone(d.fd)
                d.write_atomic("data.json", lambda f: f.write("{}"))
                with d.open_text("data.json") as f:
                    self.assertEqual(f.read(), "{}")
        finally:
            _safe_io.DIR_FD_SUPPORTED = original


    # --- #167: fallback hardening and new directory-relative primitives -----

    def _use_path_fallback(self) -> None:
        patcher = patch.object(_safe_io, "DIR_FD_SUPPORTED", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_path_fallback_refuses_symlinked_ancestor(self) -> None:
        # The fallback used to check only the leaf, so ``mkdir(parents=True)``
        # created directories through a symlinked ancestor.
        self._use_path_fallback()
        real = self.root / "real"
        real.mkdir()
        (self.root / "link").symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlinked, junctioned or non-directory component"):
            PinnedDir(self.root / "link" / "child", create=True)
        self.assertEqual(list(real.iterdir()), [])

    def test_path_fallback_refuses_junctioned_component(self) -> None:
        # ``is_symlink()`` does not detect a Windows junction; the fallback must
        # refuse one anywhere in the chain. Junctions cannot be created on POSIX,
        # so the detector is simulated for one component.
        self._use_path_fallback()
        junction = self.root / "junction"
        junction.mkdir()
        real_detector = _safe_io._is_junction
        with patch.object(_safe_io, "_is_junction", side_effect=lambda p: Path(p) == junction or real_detector(p)):
            with self.assertRaisesRegex(ValueError, "symlinked, junctioned or non-directory component"):
                PinnedDir(junction / "child", create=True)
        self.assertEqual(list(junction.iterdir()), [])

    def test_is_link_like_path_detects_junction(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        self.assertFalse(_safe_io.is_link_like_path(plain))
        self.assertFalse(_safe_io.is_link_like_path(self.root / "missing"))
        with patch.object(_safe_io, "_is_junction", return_value=True):
            self.assertTrue(_safe_io.is_link_like_path(plain))

    def test_is_link_like_detects_name_surrogate_reparse_point(self) -> None:
        class _FakeStat:
            st_mode = stat.S_IFDIR | 0o755
            st_reparse_tag = 0xA0000003  # IO_REPARSE_TAG_MOUNT_POINT (junction)

        self.assertTrue(_safe_io.is_link_like(_FakeStat()))
        _FakeStat.st_reparse_tag = 0
        self.assertFalse(_safe_io.is_link_like(_FakeStat()))

    def test_path_fallback_refuses_zero_inode_identity(self) -> None:
        # ``(st_dev, 0)`` cannot tell two directories apart, so a swap would go
        # unnoticed; such a directory must not be pinned at all.
        self._use_path_fallback()
        target = self.root / "noino"
        target.mkdir()
        real_lstat = os.lstat

        def zero_inode_lstat(path, *args, **kwargs):
            st = real_lstat(path, *args, **kwargs)
            if Path(path) == target:
                fields = list(st[:10])
                fields[stat.ST_INO] = 0
                return os.stat_result(fields)
            return st

        with patch.object(_safe_io.os, "lstat", side_effect=zero_inode_lstat):
            with self.assertRaisesRegex(ValueError, "no stable identity"):
                PinnedDir(target)

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_path_fallback_refuses_directory_swapped_for_symlink_after_pin(self) -> None:
        self._use_path_fallback()
        victim = self.root / "victim"
        victim.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        with PinnedDir(victim) as d:
            os.rename(victim, self.root / "moved")
            victim.symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "changed since it was pinned"):
                d.write_atomic("export.json", lambda f: f.write("NEW"))
            with self.assertRaisesRegex(ValueError, "changed since it was pinned"):
                d.open_text("export.json")
            with self.assertRaisesRegex(ValueError, "changed since it was pinned"):
                d.subdir("ledger", create=True)
        self.assertEqual(list(outside.iterdir()), [])

    def test_path_fallback_refuses_directory_replaced_after_pin(self) -> None:
        # A real directory renamed into place (no symlink) is a different
        # directory too; the identity re-check must catch it.
        self._use_path_fallback()
        victim = self.root / "victim"
        victim.mkdir()
        with PinnedDir(victim) as d:
            os.rename(victim, self.root / "moved")
            victim.mkdir()
            with self.assertRaisesRegex(ValueError, "changed since it was pinned"):
                d.write_atomic("export.json", lambda f: f.write("NEW"))
            with self.assertRaisesRegex(ValueError, "changed since it was pinned"):
                d.open_private_append("debug.log")
        self.assertEqual(list(victim.iterdir()), [])
        self.assertEqual(list((self.root / "moved").iterdir()), [])

    def test_path_fallback_refuses_directory_removed_after_pin(self) -> None:
        self._use_path_fallback()
        victim = self.root / "victim"
        victim.mkdir()
        with PinnedDir(victim) as d:
            victim.rmdir()
            with self.assertRaisesRegex(ValueError, "changed since it was pinned"):
                d.listdir()

    @unittest.skipUnless(_safe_io.DIR_FD_SUPPORTED and hasattr(os, "symlink"), "requires dir_fd support")
    def test_subdir_is_opened_relative_to_pinned_parent(self) -> None:
        victim = self.root / "victim"
        victim.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        moved = self.root / "moved"
        with PinnedDir(victim) as d:
            os.rename(victim, moved)
            victim.symlink_to(outside, target_is_directory=True)
            with d.subdir("ledger", create=True) as ledger:
                ledger.write_atomic("main.bean", lambda f: f.write("X"))
        self.assertEqual((moved / "ledger" / "main.bean").read_text(encoding="utf-8"), "X")
        self.assertEqual(list(outside.iterdir()), [])

    def test_subdir_creates_child(self) -> None:
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                with patch.object(_safe_io, "DIR_FD_SUPPORTED", _safe_io.DIR_FD_SUPPORTED and not fallback):
                    base = self.root / f"sub_{fallback}"
                    with PinnedDir(base, create=True) as d:
                        with d.subdir("ledger", create=True) as ledger:
                            self.assertEqual(ledger.path, base / "ledger")
                            ledger.write_atomic("main.bean", lambda f: f.write("X"))
                        with self.assertRaises(FileNotFoundError):
                            d.subdir("missing")
                self.assertEqual((base / "ledger" / "main.bean").read_text(encoding="utf-8"), "X")

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_subdir_refuses_symlinked_child(self) -> None:
        (self.root / "real").mkdir()
        (self.root / "ledger").symlink_to(self.root / "real", target_is_directory=True)
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                with patch.object(_safe_io, "DIR_FD_SUPPORTED", _safe_io.DIR_FD_SUPPORTED and not fallback):
                    with PinnedDir(self.root) as d:
                        with self.assertRaisesRegex(ValueError, "non-directory component"):
                            d.subdir("ledger", create=True)
        self.assertEqual(list((self.root / "real").iterdir()), [])

    def test_directory_helpers_round_trip(self) -> None:
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                with patch.object(_safe_io, "DIR_FD_SUPPORTED", _safe_io.DIR_FD_SUPPORTED and not fallback):
                    base = self.root / f"helpers_{fallback}"
                    with PinnedDir(base, create=True) as d:
                        self.assertIsNone(d.lstat("a.txt"))
                        tmp = d.write_temp("a.txt", lambda f: f.write("A"), mode=0o640)
                        self.assertTrue(tmp.startswith(".a.txt."))
                        d.replace(tmp, "a.txt")
                        st = d.lstat("a.txt")
                        self.assertTrue(stat.S_ISREG(st.st_mode))
                        if os.name == "posix":
                            self.assertEqual(stat.S_IMODE(st.st_mode), 0o640)
                        self.assertEqual(d.listdir(), ["a.txt"])
                        d.unlink("a.txt")
                        d.unlink("a.txt")  # missing is not an error by default
                        with self.assertRaises(FileNotFoundError):
                            d.unlink("a.txt", missing_ok=False)
                        self.assertEqual(d.listdir(), [])

    def test_write_temp_failure_removes_temp(self) -> None:
        def explode(f) -> None:
            f.write("PARTIAL")
            raise RuntimeError("boom")

        with PinnedDir(self.root) as d:
            with self.assertRaises(RuntimeError):
                d.write_temp("a.txt", explode)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_write_temp_fchmod_failure_closes_descriptor_and_removes_temp(self) -> None:
        closed = []
        real_close = os.close
        opened = []
        real_open = os.open

        def tracking_open(*a, **k):
            fd = real_open(*a, **k)
            opened.append(fd)
            return fd

        def tracking_close(fd):
            closed.append(fd)
            return real_close(fd)

        with PinnedDir(self.root) as d:
            with patch.object(_safe_io.os, "fchmod", side_effect=PermissionError("nope"), create=True):
                with patch.object(_safe_io.os, "open", side_effect=tracking_open):
                    with patch.object(_safe_io.os, "close", side_effect=tracking_close):
                        with self.assertRaises(PermissionError):
                            d.write_temp("a.txt", lambda f: f.write("x"), mode=0o600)
        self.assertTrue(opened)
        self.assertIn(opened[0], closed)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_write_temp_invalid_newline_keeps_original_error(self) -> None:
        # fdopen failing must neither mask the ValueError with EBADF nor leak the temp file.
        with PinnedDir(self.root) as d:
            with self.assertRaises(ValueError):
                d.write_temp("a.txt", lambda f: f.write("x"), newline="bogus")
        self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_open_private_append_creates_owner_only_and_appends(self) -> None:
        previous = os.umask(0o022)
        try:
            with PinnedDir(self.root) as d:
                for text in ("one\n", "two\n"):
                    fd = d.open_private_append("debug.log")
                    with os.fdopen(fd, "a", encoding="utf-8") as f:
                        f.write(text)
        finally:
            os.umask(previous)
        log = self.root / "debug.log"
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertEqual(log.read_text(encoding="utf-8"), "one\ntwo\n")

    @unittest.skipUnless(hasattr(os, "symlink"), "requires symlink support")
    def test_open_private_append_refuses_symlinked_leaf(self) -> None:
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                with patch.object(_safe_io, "DIR_FD_SUPPORTED", _safe_io.DIR_FD_SUPPORTED and not fallback):
                    base = self.root / f"leaf_{fallback}"
                    base.mkdir()
                    target = base / "target.log"
                    target.write_text("UNTOUCHED", encoding="utf-8")
                    (base / "debug.log").symlink_to(target)
                    with PinnedDir(base) as d:
                        # OSError (ELOOP), as the plain O_NOFOLLOW open reported it before.
                        with self.assertRaises(OSError) as cm:
                            d.open_private_append("debug.log")
                    self.assertIn(cm.exception.errno, (errno.ELOOP, errno.EMLINK))
                    self.assertEqual(target.read_text(encoding="utf-8"), "UNTOUCHED")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "requires mkfifo")
    def test_open_private_append_refuses_fifo_without_blocking(self) -> None:
        # A FIFO planted at the log path must be refused, never block the writer.
        fifo = self.root / "debug.log"
        os.mkfifo(fifo)
        outcome = {}

        def attempt(with_reader: bool) -> None:
            reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK) if with_reader else None
            try:
                with PinnedDir(self.root) as d:
                    fd = d.open_private_append("debug.log")
                    os.close(fd)
                outcome[with_reader] = "opened"
            except ValueError:
                outcome[with_reader] = "refused"
            except OSError:
                # Without a reader, O_NONBLOCK fails the open (ENXIO).
                outcome[with_reader] = "failed"
            finally:
                if reader is not None:
                    os.close(reader)

        for with_reader in (True, False):
            worker = threading.Thread(target=attempt, args=(with_reader,), daemon=True)
            worker.start()
            worker.join(5)
            if worker.is_alive():
                # Unblock the stuck writer so the daemon thread can exit.
                fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                os.close(fd)
                self.fail("open_private_append blocked on a FIFO")
        self.assertEqual(outcome, {True: "refused", False: "failed"})


if __name__ == "__main__":
    unittest.main()
