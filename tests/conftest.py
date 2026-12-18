"""Shared pytest fixtures."""


# --- TMPDIR leak guard (ledger devbox-tmp-inode-exhaustion) ---------------
# The devbox /tmp is a small tmpfs; on 2026-12-15 leaked tempfile dirs used
# every inode.  For the whole session, point tempfile (and every child
# process, through TMPDIR) at a private directory, kept short so AF_UNIX
# socket paths made under it stay within their 108-byte limit.
# A test that leaves something there fails the session at teardown and names
# what it left.  Use tmp_path, a `with TemporaryDirectory()` block, or
# self.addCleanup(shutil.rmtree, d) for anything made with mkdtemp.
import os as _os
import pathlib as _pathlib
import shutil as _shutil
import tempfile as _tempfile

import pytest

# Fixed-name entries that code keeps in the temp dir on purpose: one per
# host, not a leak (hamsci-dsp's iono cache, uv's lock files).  The guard
# removes them with its dir.
_TMPDIR_GUARD_ALLOW = ("hamsci_dsp_iono_cache", "uv-")


@pytest.fixture(scope="session", autouse=True)
def _tmpdir_leak_guard(tmp_path_factory):
    tmp_path_factory.getbasetemp()   # fix pytest's basetemp before TMPDIR moves
    guard = _pathlib.Path(_tempfile.mkdtemp(prefix="tg"))
    old_env, old_tempdir = _os.environ.get("TMPDIR"), _tempfile.tempdir
    _os.environ["TMPDIR"] = str(guard)
    _tempfile.tempdir = str(guard)
    try:
        yield guard
    finally:
        if old_env is None:
            _os.environ.pop("TMPDIR", None)
        else:
            _os.environ["TMPDIR"] = old_env
        _tempfile.tempdir = old_tempdir
        left = sorted(p.name for p in guard.iterdir()
                      if not p.name.startswith(_TMPDIR_GUARD_ALLOW))
        _shutil.rmtree(guard, ignore_errors=True)
        if left:
            pytest.fail(f"tests left {len(left)} entries in TMPDIR "
                        f"(first: {left[:5]}); clean up temp dirs",
                        pytrace=False)
