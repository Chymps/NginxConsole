"""The job queue: claim, run, sweep, recover, tail.

One running job per host is enforced by a partial unique index, so the claim can
never double-start. Preview and apply share the per-host queue.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace

from psycopg import errors

from . import acmereg, helper, inventory
from .config import Config
from .validate import ChangeRequest, helper_argv

log = logging.getLogger("nginx_console.jobs")

MAX_OUTPUT = 200 * 1024
TAIL_CHARS = 64 * 1024


async def _insert(cur, *, group_id, source_group, host, user_id, kind, request: ChangeRequest,
                  depends_on: str | None) -> str:
    """One job row, with its dependency in the same INSERT (never a second transaction)."""
    await cur.execute(
        """
        INSERT INTO jobs (group_id, source_group, host, user_id, kind, args, args_hash,
                          depends_on)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """,
        (group_id, source_group, host, user_id, kind,
         json.dumps(request.as_args()), request.args_hash(), depends_on))
    return str((await cur.fetchone())[0])


async def enqueue(pool, *, group_id, source_group, host, user_id, kind, request: ChangeRequest,
                  depends_on: str | None = None) -> str:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            job_id = await _insert(cur, group_id=group_id, source_group=source_group, host=host,
                                   user_id=user_id, kind=kind, request=request,
                                   depends_on=depends_on)
            await conn.commit()
    return job_id


async def queue_by_host(pool) -> dict[str, dict[str, int]]:
    """Queued and running jobs per host, for the overview's host table.

    A job that is queued for a host whose console is down never leaves 'queued', so this
    count is the only place the overview can show work waiting on a host that is not
    checking in.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT host,
                       count(*) FILTER (WHERE status = 'queued')  AS queued,
                       count(*) FILTER (WHERE status = 'running') AS running
                  FROM jobs
                 WHERE status IN ('queued', 'running')
                 GROUP BY host""")
            rows = await cur.fetchall()
    return {host: {"queued": int(queued), "running": int(running)}
            for host, queued, running in rows}


async def enqueue_run(pool, *, group_id: str, hosts: list[str], user_id: str,
                      request: ChangeRequest, after: str | None = None) -> list[str]:
    """Two phases: every selected host's dry run, then every host's real run, in host order.

    This is what Begin Process creates. All dry runs come first, so a prerequisite failure on the
    last host cancels every real run before the first host is written; the applies then run one at
    a time, each depending on the previous one, so issuance never overlaps.

    Every row is inserted *with* its dependency and the whole chain commits once: a job that
    existed for even a moment without `depends_on` was claimable, so api02's dry run could start
    while api01 was still running (REVIEW 1.7).
    """
    applies: list[str] = []
    last = after
    base = replace(request, dns_checked=False)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            # Phase 1: every host's dry run, in host order. NONE of the applies is inserted yet,
            # so a prerequisite failure on the last host cancels the whole change before the
            # first host is written (the old preview/apply per host left api01 changed while
            # api02 was still waiting for its CNAME).
            #
            # The CNAME is shared DNS, not a per-host setting. The first host checked does the
            # real lookup; later hosts are told it already passed, so they still verify their
            # local acme-dns credentials and hook but do not repeat dig (and cannot fail on a
            # stale local resolver cache).
            previews: list[tuple[str, str, ChangeRequest]] = []
            for index, host in enumerate(hosts):
                per_host = base if index == 0 else replace(base, dns_checked=True)
                preview = await _insert(cur, group_id=group_id, source_group=None, host=host,
                                        user_id=user_id, kind="preview", request=per_host,
                                        depends_on=last)
                previews.append((host, preview, per_host))
                last = preview
            # Phase 2: the real runs, chained after EVERY preview. Each apply still records the
            # preview it belongs to in `source_group`: a change can be re-checked in the same
            # group, and the unique index (source_group, host) must then allow a second run.
            for host, preview, per_host in previews:
                apply_id = await _insert(cur, group_id=group_id, source_group=preview, host=host,
                                         user_id=user_id, kind="apply", request=per_host,
                                         depends_on=last)
                last = apply_id
                applies.append(apply_id)
            await conn.commit()
    return applies


async def claim(pool, host: str) -> dict | None:
    """Claim the next runnable job for this host, or None.

    The unique index on (host) WHERE status='running' is the real guard; a violation
    is caught inside a savepoint so the transaction survives and the loop retries.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SAVEPOINT claim")
            try:
                await cur.execute(
                    """
                    WITH next AS (
                      SELECT j.id FROM jobs j
                       WHERE j.host = %s AND j.status = 'queued'
                         AND (j.depends_on IS NULL OR EXISTS
                              (SELECT 1 FROM jobs d WHERE d.id = j.depends_on
                                 AND d.status = 'succeeded'))
                       ORDER BY j.created_at
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1)
                    UPDATE jobs SET status = 'running', started_at = now()
                      FROM next WHERE jobs.id = next.id
                    RETURNING jobs.id, jobs.group_id, jobs.source_group, jobs.kind,
                              jobs.args, jobs.user_id
                    """, (host,))
            except errors.UniqueViolation:
                await cur.execute("ROLLBACK TO SAVEPOINT claim")
                await conn.commit()
                return None
            row = await cur.fetchone()
            await cur.execute("RELEASE SAVEPOINT claim")
            await conn.commit()
    if not row:
        return None
    job_id, group_id, source_group, kind, args, user_id = row
    return {"id": str(job_id), "group_id": str(group_id),
            "source_group": str(source_group) if source_group else None,
            "kind": kind, "args": args, "user_id": str(user_id), "host": host}


async def append_output(app, job_id: str, text: str) -> None:
    if not text:
        return
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                UPDATE jobs SET output = right(output || %s, %s) WHERE id = %s
                """, (text, MAX_OUTPUT, job_id))
            await conn.commit()


async def finish(app, job_id: str, *, status: str, exit_code: int | None, result: dict | None,
                 note: str | None = None) -> None:
    if note:
        await append_output(app, job_id, "\n==> %s\n" % note)
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE jobs SET status = %s, exit_code = %s, result = %s, finished_at = now()
                 WHERE id = %s
                """,
                (status, exit_code, json.dumps(result) if result else None, job_id))
            await conn.commit()


async def run_job(app, job: dict) -> None:
    config: Config = app.state.config
    request = ChangeRequest.from_args(job["args"])
    dry_run = job["kind"] == "preview"
    argv = helper_argv(request, config.helper, dry_run=dry_run)
    timeout = config.preview_timeout_s if dry_run else config.apply_timeout_s

    stdin = None
    if request.action == "register-adopt":
        # The credentials come from the sealed row, through this process, never through argv.
        store = await acmereg.load(app.state.pool, config.secret_key, request.names)
        missing = [name for name in request.names if name not in store]
        if missing:
            await finish(app, job["id"], status="failed", exit_code=None, result=None,
                         note="failed: no shared acme-dns registration for %s" % ", ".join(missing))
            return
        stdin = acmereg.as_stdin({name: store[name] for name in request.names})

    async def sink(line: str) -> None:
        await append_output(app, job["id"], line)

    run = await helper.run(config, argv, timeout=timeout, on_line=sink, stdin=stdin)
    payload = run.result if isinstance(run.result, dict) else None
    ok = run.rc == 0 and bool(payload and payload.get("ok"))
    status = "succeeded" if ok else "failed"
    note = None
    if run.timed_out:
        note = "cancelled: %s" % (run.error or "timed out")
    elif not ok:
        note = "failed: %s" % ((payload or {}).get("error", {}).get("message")
                               or run.error or "helper exited %s" % run.rc)
    await finish(app, job["id"], status=status, exit_code=run.rc, result=payload, note=note)
    if job["kind"] == "apply":
        await inventory.request_refresh(app, config.host_id)


async def sweep(app) -> int:
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                UPDATE jobs SET status = 'cancelled', finished_at = now()
                 WHERE status = 'queued' AND depends_on IS NOT NULL
                   AND EXISTS (SELECT 1 FROM jobs d WHERE d.id = jobs.depends_on
                                AND d.status IN ('failed','cancelled'))
                """)
            count = cur.rowcount
            await conn.commit()
    return count


async def recover(app) -> int:
    """A job left 'running' by a crash would block its host forever."""
    config: Config = app.state.config
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                UPDATE jobs SET status = 'failed', finished_at = now(),
                                output = right(output || %s, %s)
                 WHERE host = %s AND status = 'running'
                """, ("\n==> console restarted while this job was running\n", MAX_OUTPUT,
                      config.host_id))
            count = cur.rowcount
            await conn.commit()
    return count


async def cancel_queued(app, job_id: str) -> bool:
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE jobs SET status = 'cancelled', finished_at = now() "
                "WHERE id = %s AND status = 'queued'", (job_id,))
            ok = cur.rowcount == 1
            await conn.commit()
    return ok


async def tail(app, job_id: str) -> dict:
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT status, output, exit_code FROM jobs WHERE id = %s", (job_id,))
            row = await cur.fetchone()
    if not row:
        return {"status": "missing", "output": "", "exit_code": None}
    status, output, exit_code = row
    return {"status": status, "output": (output or "")[-TAIL_CHARS:], "exit_code": exit_code}


async def loop(app) -> None:
    config: Config = app.state.config
    log.info("job loop started for %s", config.host_id)
    while True:
        try:
            await sweep(app)
            job = await claim(app.state.pool, config.host_id)
            if job:
                log.info("running job %s (%s)", job["id"], job["kind"])
                await run_job(app, job)
                continue
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the loop must survive one bad job
            log.exception("job loop error")
        await asyncio.sleep(1.0)
