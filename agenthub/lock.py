"""A lock that works on Lustre/NFS: an atomic mkdir of a directory holding an owner record.

flock is not used (unreliable on network file systems). A lock whose owner pid is dead on
this node is taken over. A lock owned by another node (same host name, e.g. a compute node
and its login node sharing $HOME) cannot be checked by pid, so it is taken over once its
owner record has not been refreshed for ``remote_stale`` seconds.
"""
from __future__ import annotations

import json
import os
import shutil
import time
import uuid

from . import util


class Lock:
    def __init__(self, path: str, remote_stale: float = 600.0, fresh_grace: float = 30.0):
        self.path = path
        self.owner_file = os.path.join(path, "owner")
        self.remote_stale = remote_stale
        self.fresh_grace = fresh_grace
        self.nonce = None

    # -- owner record
    def _owner(self):
        try:
            with open(self.owner_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def _is_stale(self, owner) -> bool:
        if owner is None:
            # Directory exists but the owner is not written yet (or was lost). Only stale if old.
            age = time.time() - (util.mtime(self.path) or time.time())
            return age > self.fresh_grace
        if owner.get("node") == util.node():
            return not util.pid_alive(owner.get("pid", -1))
        age = time.time() - (util.mtime(self.owner_file) or 0)
        return age > self.remote_stale

    def try_acquire(self) -> bool:
        util.ensure_dir(os.path.dirname(self.path))
        for _ in range(5):
            try:
                os.mkdir(self.path, 0o700)
            except FileExistsError:
                owner = self._owner()
                if not self._is_stale(owner):
                    return False
                self._take_over(owner)
                continue
            self.nonce = uuid.uuid4().hex
            rec = {"node": util.node(), "pid": os.getpid(), "nonce": self.nonce, "time": util.iso()}
            util.atomic_write(self.owner_file, json.dumps(rec))
            return True
        return False

    def _take_over(self, seen_owner) -> None:
        tomb = "%s.dead-%s" % (self.path, uuid.uuid4().hex[:8])
        try:
            os.rename(self.path, tomb)
        except OSError:
            return  # someone else moved it first
        # Make sure we moved the lock we judged stale, not a fresh one created meanwhile.
        try:
            with open(os.path.join(tomb, "owner"), "r", encoding="utf-8") as f:
                moved = json.load(f)
        except (OSError, ValueError):
            moved = None
        same = (moved is None and seen_owner is None) or (
            moved is not None and seen_owner is not None and moved.get("nonce") == seen_owner.get("nonce")
        )
        if not same:
            try:
                os.rename(tomb, self.path)  # put the live lock back
                return
            except OSError:
                pass
        shutil.rmtree(tomb, ignore_errors=True)

    def acquire(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        while True:
            if self.try_acquire():
                return True
            if time.time() >= deadline:
                return False
            time.sleep(0.1 + 0.2 * (os.getpid() % 5) / 5.0)

    def refresh(self) -> None:
        """Show that the owner is still working (matters for owners on other nodes)."""
        try:
            os.utime(self.owner_file, None)
        except OSError:
            pass

    def held(self) -> bool:
        o = self._owner()
        return bool(o and self.nonce and o.get("nonce") == self.nonce)

    def release(self) -> None:
        if self.held():
            shutil.rmtree(self.path, ignore_errors=True)
        self.nonce = None

    def holder_alive(self) -> bool:
        """True if some live process holds the lock."""
        if not os.path.isdir(self.path):
            return False
        return not self._is_stale(self._owner())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()
