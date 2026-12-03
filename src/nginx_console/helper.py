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
import queue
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
            stdin=subprocess.PIPE if stdin is not None else None)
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

    events: queue.Queue = queue.Queue()
    stderr_parts: list[str] = []

    def pump(stream, tag: str) -> None:
        try:
            for raw in iter(stream.readline, b""):
                events.put((tag, raw.decode("utf-8", "replace")))
        finally:
            events.put((tag, None))  # end of stream
            stream.close()

    readers = [threading.Thread(target=pump, args=(proc.stderr, "err"), daemon=True),
               threading.Thread(target=pump, args=(proc.stdout, "out"), daemon=True)]
    for thread in readers:
        thread.start()

    state = HelperRun(rc=None)
    closed = {"err": False, "out": False}
    stdout_parts: list[str] = []
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout

    while not (closed["err"] and closed["out"]):
        remaining = deadline - loop.time()
        if remaining <= 0:
            state.timed_out = True
            break
        try:
            tag, text = await asyncio.wait_for(asyncio.to_thread(events.get), timeout=remaining)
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
        except queue.Empty:
            break
        if text is None:
            continue
        if tag == "err":
            stderr_parts.append(text)
        else:
            stdout_parts.append(text)

    if state.timed_out:
        state.error = "timed out after %ds" % int(timeout)
        _terminate(proc)

    try:
        state.rc = await asyncio.to_thread(proc.wait, 5)
    except subprocess.TimeoutExpired:
        proc.kill()
        state.rc = await asyncio.to_thread(proc.wait)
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


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            proc.send_signal(signal.SIGTERM)
        else:  # pragma: no cover - development on Windows
            proc.terminate()
        proc.wait(timeout=10)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
