"""Bound local HTTP work across processes sharing one billing directory."""

import asyncio
import fcntl
import hashlib
import json
import os
from contextlib import contextmanager
from threading import BoundedSemaphore, Event

from fastapi import HTTPException


def request_key(*parts):
    """Keep the public query namespace separate from owner-checked turns."""
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()


class RegistryBusy(HTTPException):
    """Transient contention on metadata, distinct from an exhausted worker pool."""


async def _with_registry_retry(operation, *args):
    # Only retry the short metadata lock before any work is dispatched.
    for delay in (0.001, 0.002, 0.004, 0.008):
        try:
            return operation(*args)
        except RegistryBusy:
            await asyncio.sleep(delay)
    return operation(*args)


class Lease(Event):
    """A local stop signal and, when enabled, a host slot held until worker drain."""

    def __init__(self, slots, key, slot):
        super().__init__()
        self.slots = slots
        self.key = key
        self.slot = slot

    def is_set(self):
        if self.slot is None:
            return super().is_set()
        if super().is_set():
            return True
        try:
            return os.pread(self.slot.fileno(), 1, 0) != b"0"
        except (OSError, ValueError):
            return True  # Stop before the next provider call if the control record is lost.

    def release(self):
        try:
            if self.slot is not None:
                self.slot.close()
        finally:
            self.slots.release()


class Admission:
    def __init__(self, limit, root=None):
        self.slots = BoundedSemaphore(limit)
        self.limit, self.root = limit, root

    @contextmanager
    def enter(self):
        lease = self.acquire()
        try:
            yield
        finally:
            lease.release()

    async def acquire_async(self, key):
        return await _with_registry_retry(self.acquire, key)

    async def cancel_async(self, key, local):
        return await _with_registry_retry(self.cancel, key, local)

    def acquire(self, key=None):
        if not self.slots.acquire(blocking=False):
            raise HTTPException(429, "server_busy_retry_later")
        try:
            slot = self._claim(key or bytes(32)) if self.root else None
            return Lease(self.slots, key, slot)
        except BaseException:
            self.slots.release()
            raise

    @contextmanager
    def _registry(self):
        # Only metadata updates share this short lock. Never wait on another process
        # from the HTTP loop or retain this lock across database or provider work.
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self._open("registry") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield guard
        except BlockingIOError:
            raise RegistryBusy(429, "server_busy_retry_later") from None
        except OSError:
            raise HTTPException(503, "admission_unavailable") from None

    def _open(self, name):
        fd = os.open(self.root / name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        return os.fdopen(fd, "r+b", buffering=0)

    @staticmethod
    def _free(slot):
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False

    def _claim(self, key):
        with self._registry() as registry:
            previous = int.from_bytes(registry.read(1), "big")
            if previous != self.limit:
                # Do not silently multiply capacity during a rolling configuration change.
                for number in range(previous):
                    with self._open(str(number)) as other:
                        if not self._free(other):
                            raise HTTPException(503, "admission_limit_mismatch")
                if os.pwrite(registry.fileno(), bytes([self.limit]), 0) != 1:
                    raise OSError("short_write")
            for number in range(self.limit):
                slot = self._open(str(number))
                try:
                    if self._free(slot):
                        # Reusing the slot resets even a cancelled or crashed owner's state.
                        if os.pwrite(slot.fileno(), b"0" + key, 0) != 33:
                            raise OSError("short_write")
                        return slot
                except BaseException:
                    slot.close()
                    raise
                slot.close()
            raise HTTPException(429, "server_busy_retry_later")

    def cancel(self, key, local):
        """Never trust an identifier alone, even when the task is in this process."""
        if isinstance(local, Lease) and local.key == key:
            local.set()
            return True
        if not self.root:
            return False
        found = False
        with self._registry() as registry:
            for number in range(int.from_bytes(registry.read(1), "big")):
                with self._open(str(number)) as slot:
                    if not self._free(slot) and os.pread(slot.fileno(), 32, 1) == key:
                        if os.pwrite(slot.fileno(), b"1", 0) != 1:
                            raise OSError("short_write")
                        found = True
        return found
