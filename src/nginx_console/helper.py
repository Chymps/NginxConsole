"""Running the helper: the only place this app starts a process.

argv is always a list, never a string; there is no shell anywhere in this module.

The read loop uses threads and a queue rather than `asyncio.create_subprocess_exec`,
because the development box runs the Selector event loop (which psycopg needs on
Windows and which cannot start subprocesses there). The behaviour is the same on the
hosts: stream stderr line by line, collect stdout, kill on timeout.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import threading
from dataclasses import dataclass, field

from .config import Config


@dataclass
class HelperRun:
    rc: int | None
    stdout: str = ""
    stderr: str = ""
    result: dict | None = None
    timed_out: bool = False
    error: str | None = None
    output: list[str] = field(default_factory=list)


async def run(config: Config, argv: list[str], *, timeout: float, on_line=None,
              stdin: str | None = None) -> HelperRun:
    full = (["sudo", "-n"] if config.helper_sudo else []) + argv
    env = dict(os.environ)
    env.setdefault("PYTHONUNBUFFERED", "1")
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv list, no shell
            full, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, bufsize=0,
            stdin=subprocess.PIPE if stdin is not None else None,
            # The helper runs under `sudo`, which is a process of its own: killing only sudo
            # orphans the root helper. Give the job its own process group and signal the group.
            start_new_session=(os.name == "posix"))
    except (FileNotFoundError, OSError) as exc:
        return HelperRun(rc=None, error="cannot run %s: %s" % (full[0], exc))
    if stdin is not None:
        # The only secret that travels this way is an acme-dns registration being adopted by a
        # second host: it must not appear in argv, where `ps` would show it.
        try:
            proc.stdin.write(stdin.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    loop = asyncio.get_running_loop()
    events: asyncio.Queue = asyncio.Queue()
    stderr_parts: list[str] = []

    def pump(stream, tag: str) -> None:
        try:
            for raw in iter(stream.readline, b""):
                _put(loop, events, (tag, raw.decode("utf-8", "replace")))
        finally:
            _put(loop, events, (tag, None))  # end of stream
            stream.close()

    readers = [threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True),
               threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True)]
    for thread in readers:
        thread.start()

    state = HelperRun(rc=None)
    closed = {"err": False, "out": False}
    stdout_parts: list[str] = []
    deadline = loop.time() + timeout

    while not (closed["err"] and closed["out"]):
        remaining = deadline - loop.time()
        if remaining <= 0:
            state.timed_out = True
            break
        try:
            tag, text = await asyncio.wait_for(events.get(), timeout=remaining)
        except asyncio.TimeoutError:
            state.timed_out = True
            break
        if text is None:
            closed[tag] = True
            continue
        if tag == "err":
            stderr_parts.append(text)
            if on_line is not None:
                await on_line(text)
        else:
            stdout_parts.append(text)
    # drain anything already queued
    while True:
        try:
            tag, text = events.get_nowait()
        except asyncio.QueueEmpty:
            break
        if text is None:
            continue
        if tag == "err":
            stderr_parts.append(text)
        else:
            stdout_parts.append(text)

    if state.timed_out:
        state.error = "timed out after %ds" % int(timeout)
        await _terminate(proc)

    try:
        state.rc = await asyncio.to_thread(proc.wait, 5)
    except subprocess.TimeoutExpired:
        _signal_group(proc, _SIGKILL)
        state.rc = await asyncio.to_thread(proc.wait, 5)
    state.stderr = "".join(stderr_parts)
    state.stdout = "".join(stdout_parts)

    if state.timed_out:
        return state

    text = state.stdout.strip()
    if not text:
        state.error = "the helper wrote nothing to stdout"
    else:
        try:
            state.result = json.loads(text)
        except ValueError:
            state.error = "the helper wrote something that is not JSON to stdout"
    return state


_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _put(loop, queue_: asyncio.Queue, item) -> None:
    """A reader thread hands one line to the event loop. A closed loop just ends the thread."""
    try:
        loop.call_soon_threadsafe(queue_.put_nowait, item)
    except RuntimeError:  # pragma: no cover - the loop is gone, the process is exiting
        pass


def _signal_group(proc: subprocess.Popen, number: int) -> None:
    """Signal the job's whole process group (sudo *and* the root helper, never just sudo)."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, number)
        elif number == _SIGKILL:
            proc.kill()
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError):
        pass


async def _terminate(proc: subprocess.Popen) -> None:
    """Ask the group to stop, then insist. Awaiting the waits keeps the event loop free."""
    if proc.poll() is not None:
        return
    _signal_group(proc, signal.SIGTERM)
    try:
        await asyncio.to_thread(proc.wait, 10)
    except subprocess.TimeoutExpired:
        _signal_group(proc, _SIGKILL)
        try:
            await asyncio.to_thread(proc.wait, 5)
        except subprocess.TimeoutExpired:  # pragma: no cover - unkillable child
            pass
