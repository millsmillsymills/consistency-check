"""Lightweight git introspection helpers for rule checks."""

from __future__ import annotations

import os
import subprocess
from contextlib import suppress
from threading import Event, Timer
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


class TrackedFilesLimitError(RuntimeError):
    """Git produced more tracked-path data than a caller agreed to retain."""


def _bounded_stdout(command: list[str], max_output_bytes: int) -> tuple[int, bytes]:
    """Run a local command while retaining at most ``max_output_bytes`` of stdout."""
    process = subprocess.Popen(  # noqa: S603
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if process.stdout is None:  # pragma: no cover - guaranteed by stdout=PIPE
        process.kill()
        process.wait()
        return 1, b""

    timed_out = Event()

    def terminate() -> None:
        timed_out.set()
        with suppress(OSError):
            process.kill()

    timer = Timer(15, terminate)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    retained = 0
    try:
        while chunk := process.stdout.read(min(65_536, max_output_bytes - retained + 1)):
            retained += len(chunk)
            if retained > max_output_bytes:
                raise TrackedFilesLimitError
            chunks.append(chunk)
        returncode = process.wait()
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(command, 15)
        return returncode, b"".join(chunks)
    except (OSError, subprocess.SubprocessError, TrackedFilesLimitError):
        with suppress(OSError):
            process.kill()
        with suppress(OSError):
            process.wait()
        raise
    finally:
        timer.cancel()
        process.stdout.close()


def tracked_files(
    repo_path: Path,
    *,
    pathspecs: Sequence[str] = (),
    max_output_bytes: int | None = None,
) -> frozenset[str] | None:
    """Return the repo-relative paths git considers tracked, or None if it cannot be asked.

    ``None`` and an empty set are different answers and callers must not
    conflate them: an empty set says "git says nothing is tracked", and every
    caller that treats the two alike grades the whole working tree, reporting
    paths the repo never committed.

    ``core.fsmonitor`` is disabled explicitly because git runs it as the
    auditing user, and the audit points this at repos it did not clone.
    """
    if not (repo_path / ".git").exists():
        return None
    try:
        command = [
            "git",
            "-c",
            "core.fsmonitor=",
            "--no-optional-locks",
            "-C",
            str(repo_path),
            "ls-files",
            "-z",
        ]
        if pathspecs:
            command.extend(("--", *pathspecs))
        if max_output_bytes is not None:
            returncode, stdout = _bounded_stdout(command, max_output_bytes)
        else:
            result = subprocess.run(
                command,
                capture_output=True,
                check=False,
                timeout=15,
            )
            returncode, stdout = result.returncode, result.stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if returncode != 0:
        return None
    # Git's default display output C-quotes unusual paths; NUL separators and
    # filesystem decoding preserve the names Path uses, including embedded
    # newlines and undecodable bytes.
    return frozenset(os.fsdecode(path) for path in stdout.split(b"\0") if path)
