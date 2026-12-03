"""Preview, apply, and the jobs pages (including the SSE tail)."""
from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from .. import auth, jobs, vhostrender
from ..config import Config
from ..steps import steps_for
from ..validate import (
    ChangeRequest,
    Invalid,
    build_add,
    build_add_block,
    build_add_names,
    build_issue_cert,
    build_register,
)

router = APIRouter()

PREVIEW_MAX_AGE_S = 15 * 60


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    context.setdefault("principal", principal)
    context.setdefault("tz_mode", getattr(request.state, "tz_mode", "local"))
    return request.app.state.templates.TemplateResponse(request, name, context,
                                                       status_code=status_code)


def _selected_hosts(form, config: Config) -> list[str]:
    chosen = [host for host in config.hosts if form.get("host_" + host)]
    return chosen or list(config.hosts)


def _summary(change: ChangeRequest) -> str:
    if change.action == "add":
        return "Create %s (%s) → %s:%s, max body %s" % (
            change.names[0], ", ".join(change.names), change.upstream_host, change.port,
            change.max_body)
    if change.action == "add-block":
        return "Add the block %s to %s → %s:%s, max body %s" % (
            change.names[0], change.site, change.upstream_host, change.port, change.max_body)
    if change.action == "add-names":
        return "Add %s to block %s of %s" % (
            ", ".join(change.names), change.block or "(its only block)", change.site)
    return "Issue the certificate that block %s of %s needs" % (change.block, change.site)


def _confirm(request: Request, config: Config, change: ChangeRequest, form,
             *, cancel: str):
    """Show what will be written and wait for a second click.

    The first Preview click used to queue jobs on every host immediately. Now it renders the
    text with the helper's own renderer (no subprocess, nothing written) and only Proceed
    queues the dry runs that produce the preview page.
    """
    return _render(request, "confirm.html", {
        "change": change, "summary": _summary(change),
        "preview": vhostrender.preview_text(config, change),
        "action": request.url.path, "cancel": cancel,
        "hosts": config.hosts, "hosts_selected": _selected_hosts(form, config),
        "names": "\n".join(change.names),
    })


async def _start_preview(request: Request, request_obj: ChangeRequest, hosts: list[str]
                         ) -> RedirectResponse:
    principal = auth.require_user(request)
    group = str(uuid.uuid4())
    previous = None
    for host in hosts:
        job_id = await jobs.enqueue(request.app.state.pool, group_id=group, source_group=None,
                                   host=host, user_id=principal.id, kind="preview",
                                   request=request_obj)
        if previous:
            await jobs.chain(request.app.state.pool, previous, job_id)
        previous = job_id
    await auth.audit(request, "change.preview",
                     detail={"group": group, "action": request_obj.action,
                             "names": request_obj.names, "hosts": hosts})
    return RedirectResponse("/changes/%s" % group, status_code=303)


@router.post("/sites/new")
async def site_new_submit(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_add(form.get("names") or "", form.get("upstream_host") or "",
                           form.get("port") or "", form.get("max_body") or "64m", config)
    except Invalid as bad:
        return _render(request, "site_new.html", {
            "upstreams": config.upstream_hosts, "hosts": config.hosts,
            "suffix": config.allowed_suffixes[0] if config.allowed_suffixes else "",
            "form": dict(form), "error": bad.message,
        }, status_code=422)
    if form.get("confirmed") != "1":
        return _confirm(request, config, change, form, cancel="/sites/new")
    return await _start_preview(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/add-names")
async def site_add_names_submit(request: Request, site: str):
    """Submitted from the dialog on the site page; errors come back with it still open."""
    auth.require_user(request)
    from .browse import render_site

    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_add_names(site, form.get("names") or "", config,
                                 block=form.get("block") or None)
    except Invalid as bad:
        return await render_site(request, site, open_add=True, add_error=bad.message,
                                 add_form=dict(form), status_code=422)
    if form.get("confirmed") != "1":
        return _confirm(request, config, change, form, cancel="/sites/%s" % site)
    return await _start_preview(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/blocks/{block}/issue")
async def site_issue_cert_submit(request: Request, site: str, block: str):
    """Issue the certificate a block's own names need (from the Domains table)."""
    auth.require_user(request)
    from .browse import render_site

    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_issue_cert(site, block, config)
    except Invalid as bad:
        return await render_site(request, site, open_issue=block, block_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return _confirm(request, config, change, form, cancel="/sites/%s" % site)
    return await _start_preview(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/blocks")
async def site_add_block_submit(request: Request, site: str):
    """A second (or third) server block in the same file, from the dialog."""
    auth.require_user(request)
    from .browse import render_site

    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_add_block(site, form.get("names") or "", form.get("upstream_host") or "",
                                 form.get("port") or "", form.get("max_body") or "64m", config)
    except Invalid as bad:
        return await render_site(request, site, open_block=True, block_error=bad.message,
                                 block_form=dict(form), status_code=422)
    if form.get("confirmed") != "1":
        return _confirm(request, config, change, form, cancel="/sites/%s" % site)
    return await _start_preview(request, change, _selected_hosts(form, config))


@router.get("/register", response_class=HTMLResponse)
async def register_page(request: Request):
    """The page behind the Register button on a preview whose names are not registered yet."""
    principal = auth.require_user(request)
    config: Config = request.app.state.config
    try:
        change = build_register(request.query_params.get("names") or "", config)
    except Invalid as bad:
        raise HTTPException(status_code=400, detail=bad.message) from bad
    return _render(request, "register.html", {
        "change": change, "names": change.names, "hosts": config.hosts,
        "stepped_up": principal.stepped_up, "crumbs_here": "register",
    })


@router.post("/register")
async def register_submit(request: Request):
    """Queue the dry run for a registration; Apply on the preview does the real call."""
    principal = auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_register(form.get("names") or "", config)
    except Invalid as bad:
        raise HTTPException(status_code=400, detail=bad.message) from bad
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_preview(request, change, _selected_hosts(form, config))


async def _group_jobs(pool, group: str) -> list[dict]:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT id, host, kind, status, exit_code, result, created_at, finished_at,
                       started_at, LEFT(output, 4000) AS output, args
                  FROM jobs WHERE group_id = %s ORDER BY created_at""", (group,))
            rows = await cur.fetchall()
    return [{"id": str(r[0]), "host": r[1], "kind": r[2], "status": r[3], "exit_code": r[4],
             "result": r[5], "created_at": r[6], "finished_at": r[7], "started_at": r[8],
             "output": r[9] or "", "args": r[10] or {}} for r in rows]


def _run_state(row: dict) -> str:
    """One sentence per host: is this a dry run, is it running, or did it stop?"""
    status = row["status"]
    if status == "queued":
        return "Queued — waiting for this host's console to pick it up."
    if status == "running":
        return "Running now. The steps below fill in as the helper reports."
    if status == "cancelled":
        return "Never ran: an earlier host failed first."
    if status == "failed":
        return ("Stopped at the step marked red — its details carry the reason, and nothing after "
                "it ran.")
    if row["kind"] == "preview":
        return ("Dry run finished. Nothing was written: no certificate issued, no file changed, "
                "nginx not reloaded. Begin Process runs it for real.")
    return "Finished. These are the commands that ran on this host."


@router.get("/changes/{group}", response_class=HTMLResponse)
async def change_page(request: Request, group: str):
    principal = auth.require_user(request)
    pool = request.app.state.pool
    rows = await _group_jobs(pool, group)
    if not rows:
        raise HTTPException(status_code=404, detail="no such change group")
    ready = all(row["status"] == "succeeded" for row in rows) and bool(rows)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM jobs WHERE source_group = %s", (group,))
            applied = (await cur.fetchone())[0]
    oldest = min((row["finished_at"] for row in rows if row["finished_at"]), default=None)
    fresh = True
    if oldest is not None:
        import datetime
        age = (datetime.datetime.now(datetime.timezone.utc) - oldest).total_seconds()
        fresh = age < PREVIEW_MAX_AGE_S
    config: Config = request.app.state.config
    change = ChangeRequest.from_args(rows[0]["args"]) if rows else None
    steps = {row["host"]: steps_for(row, change, config) for row in rows} if change else {}
    registering = bool(change and change.action == "register")
    # Only a group of *dry runs* can be started; this page is also where a run is shown.
    is_plan = all(row["kind"] == "preview" for row in rows)
    if not is_plan:
        blocked_reason = "This is the run itself — the plan was already started on this page."
    elif applied:
        blocked_reason = "This plan has already been applied."
    elif not fresh:
        blocked_reason = ("This plan is older than 15 minutes — start the change again so every "
                          "host checks the current state.")
    elif not ready:
        blocked_reason = "Not every host finished its dry run, so this cannot be started yet."
    else:
        blocked_reason = ""
    return _render(request, "change.html", {
        "group": group, "rows": rows, "steps": steps,
        "ready": ready and fresh and not applied and is_plan,
        "applied": applied, "fresh": fresh, "blocked_reason": blocked_reason,
        "run_state": {row["host"]: _run_state(row) for row in rows},
        "open_begin": request.query_params.get("begin") == "1",
        "apply_title": "Register" if registering else "Apply",
        "crumbs_here": "run", "stepped_up": principal.stepped_up if principal else False,
        "pending": any(row["status"] in ("queued", "running") for row in rows),
    })


@router.post("/changes/{group}/apply")
async def change_apply(request: Request, group: str):
    principal = auth.require_user(request)
    pool = request.app.state.pool
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))

    rows = await _group_jobs(pool, group)
    if not rows:
        raise HTTPException(status_code=404, detail="no such change group")
    if any(row["kind"] != "preview" for row in rows):
        raise HTTPException(status_code=409,
                            detail="this plan has already been started; this group is the run")
    if any(row["status"] != "succeeded" for row in rows):
        raise HTTPException(status_code=409, detail="every host preview must succeed first")

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT args, user_id, finished_at FROM jobs WHERE group_id = %s ORDER BY created_at",
                (group,))
            previews = await cur.fetchall()
            await cur.execute("SELECT count(*) FROM jobs WHERE source_group = %s", (group,))
            if (await cur.fetchone())[0]:
                raise HTTPException(status_code=409, detail="this preview was already applied")
    first_args, owner, finished = previews[0]
    if str(owner) != principal.id:
        raise HTTPException(status_code=403, detail="this preview belongs to another user")

    args = json.loads(first_args) if isinstance(first_args, str) else first_args
    request_obj = ChangeRequest.from_args(args)
    apply_group = str(uuid.uuid4())
    previous = None
    for row in rows:
        job_id = await jobs.enqueue(pool, group_id=apply_group, source_group=group,
                                    host=row["host"], user_id=principal.id, kind="apply",
                                    request=request_obj)
        if previous:
            await jobs.chain(pool, previous, job_id)
        previous = job_id
    await auth.audit(request, "change.apply",
                     detail={"preview_group": group, "group": apply_group,
                             "action": request_obj.action, "names": request_obj.names,
                             "hosts": [row["host"] for row in rows]})
    # Land on the run itself: the same page, now showing what each step actually ran.
    return RedirectResponse("/changes/%s" % apply_group, status_code=303)


@router.post("/changes/{group}/recheck")
async def change_recheck(request: Request, group: str):
    """'Done' on a step that needs the operator: check the same change again, from scratch.

    A dry run is the only thing queued here, so this is free of side effects — it exists because
    the record a user had to create is not something a helper can verify after the fact.
    """
    auth.require_user(request)
    pool = request.app.state.pool
    rows = await _group_jobs(pool, group)
    if not rows:
        raise HTTPException(status_code=404, detail="no such change group")
    request_obj = ChangeRequest.from_args(rows[0]["args"])
    hosts = [row["host"] for row in rows]
    await auth.audit(request, "change.recheck",
                     detail={"group": group, "action": request_obj.action,
                             "names": request_obj.names, "hosts": hosts})
    return await _start_preview(request, request_obj, hosts)


@router.get("/jobs", response_class=HTMLResponse)
async def job_list(request: Request):
    auth.require_user(request)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT j.id, j.host, j.kind, j.status, j.exit_code, j.created_at,
                       j.finished_at, u.username, j.args
                  FROM jobs j JOIN users u ON u.id = j.user_id
                 ORDER BY j.created_at DESC LIMIT 100""")
            rows = await cur.fetchall()
    return _render(request, "jobs.html", {
        "rows": [{"id": str(r[0]), "host": r[1], "kind": r[2], "status": r[3],
                  "exit_code": r[4], "created_at": r[5], "finished_at": r[6],
                  "username": r[7], "args": r[8]} for r in rows]})


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_page(request: Request, job_id: str):
    auth.require_user(request)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT j.id, j.host, j.kind, j.status, j.exit_code, j.output, j.result,
                       j.created_at, j.started_at, j.finished_at, u.username, j.args,
                       j.group_id, j.source_group
                  FROM jobs j JOIN users u ON u.id = j.user_id WHERE j.id = %s""", (job_id,))
            row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="no such job")
    job = {"id": str(row[0]), "host": row[1], "kind": row[2], "status": row[3],
           "exit_code": row[4], "output": row[5], "result": row[6], "created_at": row[7],
           "started_at": row[8], "finished_at": row[9], "username": row[10], "args": row[11],
           "group_id": str(row[12]), "source_group": str(row[13]) if row[13] else None}
    return _render(request, "job.html", {"job": job, "crumbs_here": "job %s" % job_id[:8]})


@router.get("/jobs/{job_id}/stream")
async def job_stream(request: Request, job_id: str):
    auth.require_user(request)

    async def events():
        sent = 0
        for _ in range(1800):
            if await request.is_disconnected():
                break
            state = await jobs.tail(request.app.state, job_id)
            output = state["output"]
            if len(output) > sent:
                chunk = output[sent:]
                sent = len(output)
                for line in chunk.splitlines():
                    yield "data: %s\n\n" % json.dumps({"line": line})
            yield "data: %s\n\n" % json.dumps({"status": state["status"]})
            if state["status"] in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(1.0)

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/cancel")
async def job_cancel(request: Request, job_id: str):
    principal = auth.require_user(request)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    ok = await jobs.cancel_queued(request.app.state, job_id)
    await auth.audit(request, "job.cancelled", ok=ok, detail={"job": job_id})
    if not ok:
        raise HTTPException(status_code=409, detail="only a queued job can be cancelled")
    return RedirectResponse("/jobs/%s" % job_id, status_code=303)
