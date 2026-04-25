"""Async wrapper around the ``adb`` CLI.

All methods spawn ``adb`` from the user's ``PATH`` via ``asyncio.create_subprocess_exec``
to keep the orchestrator's event loop unblocked.  Pass ``device_serial`` when
multiple devices are attached; otherwise ``adb`` picks the only device.
"""

from __future__ import annotations

import asyncio
import shutil

import structlog

log = structlog.get_logger(__name__)

DEFAULT_TIMEOUT = 20.0


class AdbError(RuntimeError):
    """Raised when an ``adb`` invocation fails (non-zero exit or timeout)."""

    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class AdbDriver:
    """Subprocess wrapper around ``adb`` for screencap and input injection."""

    def __init__(self, adb_path: str = "adb") -> None:
        resolved = shutil.which(adb_path) or adb_path
        self._adb = resolved

    # ----------------------------------------------------------------- raw exec

    async def _run(
        self,
        args: list[str],
        *,
        device_serial: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        capture_stdout: bool = True,
    ) -> tuple[bytes, bytes]:
        cmd: list[str] = [self._adb]
        if device_serial:
            cmd.extend(["-s", device_serial])
        cmd.extend(args)

        log.debug("adb.exec", cmd=cmd)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            with _suppress():
                proc.kill()
            raise AdbError(f"adb timed out after {timeout}s: {' '.join(args)}") from None

        if proc.returncode != 0:
            err = (stderr or b"").decode("utf-8", errors="replace").strip()
            raise AdbError(
                f"adb {' '.join(args)} failed (rc={proc.returncode}): {err}",
                returncode=proc.returncode,
                stderr=err,
            )
        return stdout or b"", stderr or b""

    # ----------------------------------------------------------- public commands

    async def screencap(self, *, device_serial: str | None = None) -> bytes:
        """Capture the device screen and return PNG bytes."""
        stdout, _ = await self._run(
            ["exec-out", "screencap", "-p"],
            device_serial=device_serial,
            timeout=15.0,
        )
        if not stdout.startswith(b"\x89PNG"):
            raise AdbError("screencap returned non-PNG payload")
        return stdout

    async def tap(self, x: int, y: int, *, device_serial: str | None = None) -> None:
        """Inject a single tap at ``(x, y)`` in screen pixels."""
        await self._run(
            ["shell", "input", "tap", str(int(x)), str(int(y))],
            device_serial=device_serial,
            timeout=10.0,
            capture_stdout=False,
        )

    async def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 300,
        *,
        device_serial: str | None = None,
    ) -> None:
        """Inject a swipe gesture.

        Use the same start and end point with ``duration_ms=600`` to long-press.
        """
        await self._run(
            [
                "shell",
                "input",
                "swipe",
                str(int(x1)),
                str(int(y1)),
                str(int(x2)),
                str(int(y2)),
                str(int(duration_ms)),
            ],
            device_serial=device_serial,
            timeout=max(10.0, duration_ms / 1000 + 5.0),
            capture_stdout=False,
        )

    async def long_press(
        self,
        x: int,
        y: int,
        duration_ms: int = 600,
        *,
        device_serial: str | None = None,
    ) -> None:
        """Convenience: long-press at ``(x, y)`` (implemented via ``swipe``)."""
        await self.swipe(x, y, x, y, duration_ms=duration_ms, device_serial=device_serial)

    async def key_event(self, keycode: int | str, *, device_serial: str | None = None) -> None:
        """Inject a keyevent (e.g. ``KEYCODE_PASTE`` = 279)."""
        await self._run(
            ["shell", "input", "keyevent", str(keycode)],
            device_serial=device_serial,
            timeout=10.0,
            capture_stdout=False,
        )

    async def shell(
        self,
        argv: list[str],
        *,
        device_serial: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> str:
        """Run an arbitrary ``adb shell`` command and return decoded stdout.

        Use for IME-broker style broadcasts (ADBKeyBoard) and other one-off
        invocations not worth a dedicated wrapper.
        """
        stdout, _ = await self._run(
            ["shell", *argv],
            device_serial=device_serial,
            timeout=timeout,
        )
        return stdout.decode("utf-8", errors="replace")

    async def dumpsys_notification(self, *, device_serial: str | None = None) -> str:
        """Run ``adb shell dumpsys notification`` and return the raw output.

        Useful for debugging only — production capture relies on the APK
        :class:`NotificationListenerService`.
        """
        stdout, _ = await self._run(
            ["shell", "dumpsys", "notification"],
            device_serial=device_serial,
            timeout=20.0,
        )
        return stdout.decode("utf-8", errors="replace")

    async def devices(self) -> list[str]:
        """Return the serials of currently-attached devices."""
        stdout, _ = await self._run(["devices"], timeout=5.0)
        out: list[str] = []
        for line in stdout.decode("utf-8", errors="replace").splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                out.append(parts[0])
        return out


class _suppress:
    """Tiny context manager that swallows exceptions (avoids importing contextlib)."""

    def __enter__(self) -> "_suppress":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:  # noqa: ANN001
        return True
