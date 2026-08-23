#!/usr/bin/env python3
"""Small cross-process single-instance guard for one scheduler folder."""
from __future__ import annotations

import os
from pathlib import Path


class InstanceLock:
    def __init__(self, base_dir: Path, name: str = "truth_scheduler") -> None:
        self.path = Path(base_dir) / f".{name}.instance.lock"
        self.fd: int | None = None

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if os.name == "nt":
            # Do NOT use os.kill(pid, 0) on Windows: Python maps non-console
            # signals to TerminateProcess. Query a process handle instead.
            try:
                import ctypes
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                handle = ctypes.windll.kernel32.OpenProcess(
                    PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
                )
                if handle:
                    ctypes.windll.kernel32.CloseHandle(handle)
                    return True
                return False
            except Exception:
                # Be conservative if Windows process querying itself fails.
                return True
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    def acquire(self) -> bool:
        for _ in range(2):
            try:
                self.fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(self.fd, str(os.getpid()).encode("ascii", errors="ignore"))
                return True
            except FileExistsError:
                try:
                    raw = self.path.read_text(encoding="ascii").strip()
                    pid = int(raw or "0")
                except Exception:
                    pid = 0
                if self._pid_alive(pid):
                    return False
                # Stale lock left after crash/reboot.
                try:
                    self.path.unlink()
                except OSError:
                    return False
        return False

    def release(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        try:
            self.path.unlink()
        except OSError:
            pass

    def __enter__(self):
        if not self.acquire():
            raise RuntimeError("another scheduler instance is already running")
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
