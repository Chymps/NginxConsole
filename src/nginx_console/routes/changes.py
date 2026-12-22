"""Preview, apply, and the jobs pages (including the SSE tail)."""
from __future__ import annotations

import asyncio
import difflib
import json
import re
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from .. import acmereg, auth, helper, jobs, vhostrender
from ..config import Config
from ..steps import group_prereqs, steps_for
from ..validate import (
    ChangeRequest,
    Invalid,
    build_add,
    build_add_block,
    build_add_names,
    build_disable,
    build_edit_block,
    build_enable,
    build_extract_block,
    build_issue_cert,
    build_lift_shared,
    build_remove_names,
    build_restore,
    helper_argv,
)

router = APIRouter()


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    context.setdefault("principal", principal)
    context.setdefault("tz_mode", getattr(request.state, "tz_mode", "local"))
    return request.app.state.templates.TemplateResponse(request, name, context,
                                                       status_code=status_code)


def _stored_change(rows: list[dict]) -> ChangeRequest:
    """The change a group belongs to, without a per-host `dns_checked` job option."""
    args = dict(rows[0].get("args") or {})
    args.pop("dns_checked", None)
    return ChangeRequest.from_args(args)


def _uuid_or_404(value: str, what: str = "job") -> None:
    """A malformed id in the path must be a 404, not a query Postgres refuses."""
    try:
        uuid.UUID(value)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=404, detail="no such %s" % what) from exc


def _selected_hosts(form, config: Config) -> list[str]:
    chosen = [host for host in config.hosts if form.get("host_" + host)]
    if chosen:
        return chosen
    if form.get("hosts_requested"):
        # The form asked (it rendered the checkboxes) and every one came back empty: that used to
        # mean "all hosts", which queued the change on hosts the operator had deliberately unticked.
        raise HTTPException(status_code=422, detail="choose at least one host")
    return list(config.hosts)


def _summary(change: ChangeRequest) -> str:
    if change.action == "add":
        if change.no_cert:
            return "Create %s (%s) → %s:%s, proxy only on port 80 (no certificate yet)" % (
                change.names[0], ", ".join(change.names), change.upstream_host, change.port)
        return "Create %s (%s) → %s:%s, max body %s" % (
            change.names[0], ", ".join(change.names), change.upstream_host, change.port,
            change.max_body)
    if change.action == "add-block":
        return "Add the block %s to %s → %s:%s, max body %s" % (
            change.names[0], change.site, change.upstream_host, change.port, change.max_body)
    if change.action == "add-names":
        if change.no_cert:
            return ("Add %s to block %s of %s — names only, no certificate yet"
                    % (", ".join(change.names), change.block or "(its only block)", change.site))
        return "Add %s to block %s of %s" % (
            ", ".join(change.names), change.block or "(its only block)", change.site)
    if change.action == "extract-block":
        return "Move block %s out of %s into a file of its own%s" % (
            change.block, change.site,
            ", keeping the certificate it shares" if getattr(change, "keep_cert", False) else "")
    if change.action == "lift-shared":
        return "Lift the http-level directives out of %s into conf.d" % change.site
    if change.action == "edit-block":
        return ("Change block %s of %s: proxy to %s:%s, max body %s"
                % (change.block, change.site, change.upstream_host, change.port, change.max_body))
    if change.action == "remove-names":
        return "Stop serving %s on block %s of %s" % (
            ", ".join(change.names), change.block, change.site)
    if change.action == "disable":
        return "Disable %s: archive a copy, then remove its sites-enabled entry" % change.site
    if change.action == "enable":
        return "Enable %s: restore its sites-enabled entry from sites-available" % change.site
    if change.action == "restore":
        archive = change.archive or ""
        if re.fullmatch(r"[0-9a-f]{64}", archive):
            # Each host restores its own identical copy of this version (named by content).
            return "Restore %s to archived version %s on every host" % (change.site, archive[:10])
        return "Restore %s from %s" % (change.site, archive)
    return "Issue the certificate that block %s of %s needs" % (change.block, change.site)


def _cert_sans(model, cert_name: str) -> list[str]:
    """The SANs of one lineage, from the first host that reports it."""
    for rows in model.certs.values():
        for cert in rows:
            if cert.get("name") == cert_name:
                return list(cert.get("names") or [])
    return []


def _covering_lineage(model, names: list[str]) -> str:
    """The first lineage whose SANs cover every name, if any — the helper's reuse rule."""
    from ..viewmodel import covered_by_sans

    for rows in model.certs.values():
        for cert in rows:
            if all(covered_by_sans(cert.get("names") or [], name) for name in names):
                return str(cert.get("name") or "")
    return ""


async def _plan_for(request: Request, change: ChangeRequest) -> dict | None:
    """What the review page can know about the certificate before the helper's dry run.

    There is no helper result yet, and `_cert` used to fall back to `request.names[0]` for the
    lineage: adding loyalty.planckly.com to chat2 therefore reviewed as "expand the lineage
    loyalty.planckly.com". The inventory knows the block and its real lineage, so hand it over.
    """
    if change.action not in ("add-names", "add-block", "issue-cert", "extract-block"):
        return None
    from .. import viewmodel

    model = await viewmodel.load(request.app)
    site = model.site(change.site or "")
    block = None
    if site is not None and change.block:
        block = next((item for item in site.managed_blocks
                      if item["block"] == change.block), None)

    if change.action == "extract-block":
        if site is None or block is None:
            return None
        names = list(block.get("names") or []) or list(change.names)
        primary = names[0] if names else block["block"]
        cert_name = block.get("cert_name") or ""
        keep = bool(getattr(change, "keep_cert", False))
        # The helper reuses the lineage when the block owns it and it is already named after the
        # new file; a shared or differently named lineage gets a new one. `shared_with` is the
        # inventory's cross-file ownership signal.
        if not keep and cert_name == primary and not block.get("shared_with"):
            mode = "reuse"
        elif keep:
            mode = "keep"
        else:
            mode = "issue"
        return {"cert": {"mode": mode,
                         "cert_name": cert_name if mode in ("reuse", "keep") else primary},
                "names": {"after": names}}

    if change.action == "add-names":
        if block is None:
            return None
        before = list(block.get("names") or [])
        names = before + [name for name in change.names if name not in before]
        cert_name = block.get("cert_name") or block["block"]
        sans = _cert_sans(model, cert_name)
        mode = "covered" if sans and all(
            viewmodel.covered_by_sans(sans, name) for name in change.names) else "expand"
        return {"cert": {"mode": mode, "cert_name": cert_name},
                "names": {"after": names}}

    if change.action == "add-block":
        names = list(change.names)
        covering = _covering_lineage(model, names)
        return {"cert": {"mode": "reuse" if covering else "issue",
                         "cert_name": covering or names[0]},
                "names": {"after": names}}

    if block is None:
        # issue-cert on a site with no matching managed block: the helper's own result will decide.
        return None
    names = list(block.get("names") or []) or list(change.names)
    covering = _covering_lineage(model, names)
    if covering:
        return {"cert": {"mode": "reuse", "cert_name": covering},
                "names": {"after": names}}
    cert_name = block.get("cert_name") or ""
    owned = bool(cert_name) and (cert_name == block["block"] or not block.get("shared_with"))
    if owned:
        return {"cert": {"mode": "expand", "cert_name": cert_name},
                "names": {"after": names}}
    # Shared, and not named after the block: the helper issues a new lineage named after the block
    # (VERIFY A7). A lineage named after the block itself cannot be duplicated; the run says so.
    return {"cert": {"mode": "issue", "cert_name": block["block"]},
            "names": {"after": names}}


def _http_cert_command(change: ChangeRequest, *, cert_name: str = "",
                       names: list[str] | None = None, redirect: bool = False,
                       install: bool = False) -> str:
    """The certbot command for the HTTP challenge, with the lineage and every name.

    `install=True` is the Add Site case: there is no TLS block yet, so certbot's nginx installer
    adds it (and the redirect). For an existing vhost the certificate path is already in the
    block, so `certonly --nginx` only performs the challenge and our deploy hook reloads nginx.
    """
    cert_name = cert_name or (change.names[0] if change.names else "")
    names = names or change.names
    flags = " ".join("-d %s" % name for name in names)
    if install:
        opts = " --redirect" if redirect else ""
        return ("sudo certbot --nginx%s --cert-name %s %s"
                % (opts, cert_name, flags)).strip()
    return ("sudo certbot certonly --nginx --expand --cert-name %s %s "
            "--deploy-hook 'systemctl reload nginx'" % (cert_name, flags)).strip()


async def _confirm(request: Request, config: Config, change: ChangeRequest, form,
                   *, cancel: str):
    """Show what will be written, and the steps that will run, before anything starts.

    Begin Process on this page is the one authorization: it creates the whole chain (dry run,
    then the real run) for every selected host.
    """
    principal = getattr(request.state, "principal", None)
    hosts = _selected_hosts(form, config)
    plan = await _plan_for(request, change) or {}
    steps = {
        host: steps_for({"host": host, "kind": "preview", "status": "queued", "result": None,
                         "output": "", "id": "plan"}, change, config, plan=plan)
        for host in hosts
    }
    # DNS is shared by every host. Fold the planned per-host prerequisite into one step above
    # the host cards, and leave the cards with only their host-specific work.
    dns_step = group_prereqs([step for host_steps in steps.values() for step in host_steps])
    for host_steps in steps.values():
        host_steps[:] = [step for step in host_steps if step["key"] != "prereqs"]
    if change.action in ("extract-block", "lift-shared", "restore"):
        # The files are computed by the helper from the file it is about to change; rendering
        # them here would be a second implementation. The steps after the dry run show both diffs.
        preview = {"text": "", "kind": "none", "path": "", "diff": "",
                   "note": "The new file and the old file's diff appear on the run page: the dry run "
                           "computes them from the files as they are on each host."}
    elif change.action in ("disable", "enable"):
        preview = {"text": "", "kind": "none", "path": "", "diff": "",
                   "note": ("Only the sites-enabled entry moves: the vhost itself is not edited or "
                            "deleted. Disable archives a copy first, then a failed nginx -t puts the "
                            "entry back.")}
    else:
        current = await _current_text(request, change)
        preview = vhostrender.preview_text(config, change, current=current)
        preview["diff"] = _unified(current, preview.get("text") or "",
                                  preview.get("path") or "", change)
    cert_command = ""
    if change.action == "add" and change.no_cert:
        cert_command = _http_cert_command(change, redirect=True, install=True)
    elif change.action == "add-names" and change.no_cert:
        planned = plan or {}
        cert = planned.get("cert") or {}
        names = (planned.get("names") or {}).get("after") or []
        if names:
            cert_command = _http_cert_command(
                change, cert_name=cert.get("cert_name") or change.block or names[0],
                names=names)
    return _render(request, "confirm.html", {
        "change": change, "summary": _summary(change),
        "preview": preview,
        "action": request.url.path, "cancel": cancel,
        "hosts": hosts, "hosts_selected": hosts, "steps": steps, "dns_step": dns_step,
        "stepped_up": principal.stepped_up if principal else False,
        "names": "\n".join(change.names),
        "cert_command": cert_command,
    })


async def _current_text(request: Request, change: ChangeRequest) -> str:
    """The file as a host reports it now, for the diff. Empty when it is a new file."""
    if change.action == "add":
        return ""
    key = change.site or ""
    if not key:
        return ""
    from .. import viewmodel
    model = await viewmodel.load(request.app)
    site = model.site(key)
    if site is None:
        return ""
    for host in site.hosts:
        text = site.raw_by_host.get(host) or ""
        if text:
            return text
    return ""


def _unified(current: str, new: str, path: str, change: ChangeRequest) -> str:
    """A unified diff of the file, for the review page's green/red rendering."""
    if not new:
        return ""
    before = current.splitlines(keepends=True)
    after = new.splitlines(keepends=True)
    name = path or (change.site or change.names[0] if change.names else "vhost")
    diff = difflib.unified_diff(before, after, fromfile="a/%s" % name, tofile="b/%s" % name, n=3)
    return "".join(diff)


async def _start_run(request: Request, request_obj: ChangeRequest, hosts: list[str],
                     *, after: str | None = None, group: str | None = None) -> RedirectResponse:
    """Begin Process: dry-run every selected host, then run the real change, in configured order.

    The step-up code was already checked by the caller, so this request is the authorization:
    both kinds of job are created here, from one validated request, with the real runs depending
    on every host's dry run, not just their own.

    `group` reuses an existing group when the change is being *checked again* — after a DNS record
    was created, or a name registered. Staying in the same group is what keeps the run page one
    page: the step you were looking at keeps its content and shows a spinner instead of a button.
    """
    principal = auth.require_user(request)
    group = group or str(uuid.uuid4())
    # A chain group holds two jobs per host (its dry run and its real run), so a caller that built
    # the host list from the group's rows would ask for the same host twice — the unique index on
    # (source_group, host) then refuses the second apply, which is how this was caught.
    hosts = list(dict.fromkeys(hosts))
    await jobs.enqueue_run(request.app.state.pool, group_id=group, hosts=hosts,
                           user_id=principal.id, request=request_obj, after=after)
    await auth.audit(request, "change.apply",
                     detail={"group": group, "action": request_obj.action,
                             "names": request_obj.names, "hosts": hosts, "chained": True})
    return RedirectResponse("/changes/%s" % group, status_code=303)


@router.post("/sites/new")
async def site_new_submit(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_add(form.get("names") or "", form.get("upstream_host") or "",
                           form.get("port") or "", form.get("max_body") or "64m", config,
                           no_cert=form.get("no_cert") == "1")
    except Invalid as bad:
        return _render(request, "site_new.html", {
            "upstreams": config.upstream_hosts, "hosts": config.hosts,
            "suffix": config.allowed_suffixes[0] if config.allowed_suffixes else "",
            "form": dict(form), "error": bad.message,
        }, status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/new")
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/remove-names")
async def site_remove_names_submit(request: Request, site: str):
    """Remove names from a block, from the site page; errors come back with the dialog open."""
    auth.require_user(request)
    from .browse import render_site

    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_remove_names(site, form.get("names") or "", config,
                                    block=form.get("block") or None)
    except Invalid as bad:
        return await render_site(request, site, open_remove=True, remove_error=bad.message,
                                 remove_form=dict(form), status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/add-names")
async def site_add_names_submit(request: Request, site: str):
    """Submitted from the dialog on the site page; errors come back with it still open."""
    auth.require_user(request)
    from .browse import render_site

    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_add_names(site, form.get("names") or "", config,
                                 block=form.get("block") or None,
                                 no_cert=form.get("no_cert") == "1")
    except Invalid as bad:
        return await render_site(request, site, open_add=True, add_error=bad.message,
                                 add_form=dict(form), status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/blocks/{block}/edit")
async def site_edit_block_submit(request: Request, site: str, block: str):
    """Change a block's upstream and/or max body, from the card's dialog."""
    auth.require_user(request)
    from .browse import render_site

    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_edit_block(site, block, form.get("upstream_host") or "",
                                  form.get("port") or "", form.get("max_body") or "64m", config)
    except Invalid as bad:
        return await render_site(request, site, open_edit=block, edit_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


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
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/lift-shared")
async def site_lift_shared_submit(request: Request, site: str):
    """Review, then start the chain that lifts this file's http-level directives into conf.d."""
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_lift_shared(site, config)
    except Invalid as bad:
        from .browse import render_site
        return await render_site(request, site, open_lift=True, lift_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/disable")
async def site_disable_submit(request: Request, site: str):
    """Review, then start the chain that takes the site out of sites-enabled."""
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_disable(site, config)
    except Invalid as bad:
        from .browse import render_site
        return await render_site(request, site, open_disable=True, disable_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/enable")
async def site_enable_submit(request: Request, site: str):
    """Review, then start the chain that puts the site back into sites-enabled."""
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    try:
        change = build_enable(site, config)
    except Invalid as bad:
        from .browse import render_site
        return await render_site(request, site, open_enable=True, enable_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/restore")
async def site_restore_submit(request: Request, site: str):
    """Review, then start the chain that copies an archived version back over the vhost."""
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    archive = form.get("archive") or ""
    try:
        change = build_restore(site, archive, config)
    except Invalid as bad:
        from .browse import render_site
        return await render_site(request, site, open_restore=archive, restore_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


@router.post("/sites/{site}/extract-block")
async def site_extract_block_submit(request: Request, site: str):
    """Review, then start the chain that moves one block into a managed file of its own."""
    auth.require_user(request)
    config: Config = request.app.state.config
    form = await request.form()
    block = form.get("block") or ""
    try:
        change = build_extract_block(site, block, bool(form.get("keep_cert")), config)
    except Invalid as bad:
        from .browse import render_site
        return await render_site(request, site, open_extract=block, extract_error=bad.message,
                                 status_code=422)
    if form.get("confirmed") != "1":
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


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
        return await _confirm(request, config, change, form, cancel="/sites/%s" % site)
    principal = auth.require_user(request)
    await auth.require_stepup(request, principal, form.get("totp"))
    return await _start_run(request, change, _selected_hosts(form, config))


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


def _run_state(preview: dict | None, apply_row: dict | None) -> str:
    """One sentence per host for the chain: dry run, real run, or where it stopped."""
    if apply_row and apply_row["status"] == "running":
        return "Real run in progress."
    if apply_row and apply_row["status"] == "succeeded":
        return ("Finished. The dry run passed and the real run followed automatically; these "
                "are the commands it ran.")
    if apply_row and apply_row["status"] == "failed":
        return ("The real run stopped at the step marked red — its reason is above, and nothing "
                "after it ran.")
    if preview and preview["status"] == "failed":
        if apply_row and apply_row["status"] == "cancelled":
            return ("Dry run stopped at the step marked red — its reason is above. Nothing was "
                    "written. The real run was cancelled because of it.")
        return ("Dry run stopped at the step marked red — its reason is above. Nothing "
                "was written, and the real run will not start.")
    if preview and preview["status"] == "queued":
        return "Dry run queued — waiting for this host's console."
    if preview and preview["status"] == "running":
        return "Dry run in progress, checking this host. Nothing is written by it."
    if preview and preview["status"] == "succeeded":
        return "Dry run passed — the real run starts after every selected host passes its check."
    if apply_row and apply_row["status"] == "cancelled":
        return "Cancelled: another host stopped the run first."
    return "Queued — waiting for this host's console."


def _failure_rows(card: dict) -> list[dict]:
    """The failed rows of the *current* attempt, not every attempt this group ever had.

    A group accumulates attempts: register, then Done adds a fresh preview/apply pair. The old
    failed preview stays in `jobs` forever, so scanning the whole list kept the red reason and its
    Done button on a page whose latest attempt had succeeded (and on which the prereq step was
    already green).
    """
    preview, apply_row = card.get("preview"), card.get("apply")
    if apply_row and apply_row["status"] == "failed":
        return [apply_row]
    if (preview and preview["status"] == "failed"
            and (apply_row is None or apply_row["status"] in ("queued", "cancelled"))):
        return [preview]
    return []


def _failure(rows: list[dict]) -> str:
    """The reason the chain on this host stopped: the helper's own sentence, not a raw log tail."""
    for row in reversed(rows):
        message = (((row.get("result") or {}).get("error") or {}).get("message") or "").strip()
        if message:
            return message
        # A helper that died before it could print JSON: its last line is why it exited non-zero.
        lines = [line.strip() for line in (row.get("output") or "").splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return ""


def _fix(rows: list[dict], change: "ChangeRequest") -> dict | None:
    """The action that unblocks this failure, when the console can name one.

    `shared_definition` means the block uses a directive its own file defines at http level: the
    lift is the way out, and it is one button away on the site page.
    """
    for row in rows:
        if row["kind"] == "adopt":
            continue
        code = ((row.get("result") or {}).get("error") or {}).get("code") or ""
        if code == "shared_definition" and change.site:
            return {"href": "/sites/%s?lift=1" % change.site,
                    "text": "Lift the shared directives, then press Done"}
    return None


def _attempts(jobs: list[dict]) -> list[dict]:
    """Split this host's jobs into attempts, oldest first.

    A chain inserts its preview and apply with the **same** `created_at`, so the order of those two
    rows carries no meaning. They are one attempt, keyed by that timestamp; a re-check appends a
    new pair with a newer one. (Hand-built rows in tests have no timestamp; there the chain order
    is walked instead, which is how a chain is written.)
    """
    if any("created_at" not in row for row in jobs):
        attempts: list[dict] = []
        current = None
        for row in jobs:
            if row["kind"] == "preview":
                current = {"preview": row, "apply": None}
                attempts.append(current)
            elif row["kind"] == "apply" and current is not None:
                current["apply"] = row
        return attempts
    by_time: dict[object, dict] = {}
    for row in jobs:
        if row["kind"] not in ("preview", "apply"):
            continue
        by_time.setdefault(row["created_at"], {"preview": None, "apply": None})[row["kind"]] = row
    return [by_time[key] for key in sorted(by_time)]


def _steps_row(attempts: list[dict]) -> dict | None:
    """The result the timeline shows: the latest attempt's apply, else its preview, else history.

    The apply wins *inside* an attempt because it carries the facts of the real run (`nginx_test`,
    `reload`, `probes`). A preview result has those keys but null, so using it left the last steps
    as numbers on a finished page. While a fresh attempt is still queued, the previous attempt's
    result keeps the timeline readable.
    """
    for attempt in reversed(attempts):
        for kind in ("apply", "preview"):
            row = attempt.get(kind)
            if row and row.get("result"):
                return row
    return None


def _failure_rows(attempt: dict | None) -> list[dict]:
    """The failed rows of the *current* attempt, not every attempt this group ever had.

    A group accumulates attempts: register, then Done adds a fresh preview/apply pair. The old
    failed preview stays in `jobs` forever, so scanning the whole list kept the red reason and its
    Done button on a page whose latest attempt had succeeded (and on which the prereq step was
    already green).
    """
    if not attempt:
        return []
    preview, apply_row = attempt.get("preview"), attempt.get("apply")
    if apply_row and apply_row["status"] == "failed":
        return [apply_row]
    if (preview and preview["status"] == "failed"
            and (apply_row is None or apply_row["status"] in ("queued", "cancelled"))):
        return [preview]
    return []


def _adopt_state(row: dict | None) -> str:
    """What the adopt job on *this* host is doing, when the cluster shares a registration."""
    if not row:
        return ""
    status = row["status"]
    if status in ("queued", "running"):
        return "Copying the shared acme-dns registration to this host…"
    if status == "succeeded":
        return ("The shared acme-dns registration is already on this host — nothing to register. "
                "When the CNAME resolves from here, press Done to check again.")
    if status == "failed":
        return "Copying the shared acme-dns registration to this host failed — see its job log."
    return ""


def _applied_hosts(rows: list[dict]) -> set[str]:
    """Hosts whose real run has already succeeded for this change group.

    A group accumulates attempts (Register, then Done, then Done again). Once an apply has
    succeeded on a host, that host already holds this exact change; later attempts must not
    re-run it, and `add` would refuse it with "site already exists".
    """
    return {row["host"] for row in rows
            if row["kind"] == "apply" and row["status"] == "succeeded"}


def _pending_hosts(rows: list[dict], config: Config) -> list[str]:
    """The selected hosts still needing this change, in the configured order."""
    present = {row["host"] for row in rows}
    applied = _applied_hosts(rows)
    return [host for host in config.hosts if host in present and host not in applied]


def _applied_attempt(attempts: list[dict]) -> dict | None:
    """The newest attempt whose real run succeeded, if the host is already applied."""
    for attempt in reversed(attempts):
        apply_row = attempt.get("apply")
        if apply_row and apply_row["status"] == "succeeded":
            return attempt
    return None


def _cards(rows: list[dict], change: ChangeRequest, config: Config) -> list[dict]:
    """One card per host for the jobs of this change, in configured host order.

    A group holds every attempt: a re-check adds another preview/apply pair rather than starting a
    new page. `_attempts` groups them, and the newest attempt decides the state, the failure and the
    retry; the steps come from that attempt's apply when it has run (else its preview), falling back
    to an older attempt only while a fresh one is still queued.
    """
    by_host: dict[str, dict] = {}
    order: list[str] = []
    for row in rows:
        host = row["host"]
        if host not in by_host:
            by_host[host] = {"host": host, "preview": None, "apply": None, "adopt": None,
                             "result_row": None, "jobs": []}
            order.append(host)
        by_host[host][row["kind"]] = row
        by_host[host]["jobs"].append(row)
        if row.get("result") and row["kind"] != "adopt":
            # An adopt result describes the registration copy, not the change: its `names` is a
            # list of name rows, so it cannot drive the timeline (and 500'd the page when it did).
            by_host[host]["result_row"] = row
    cards = []
    for host in order:
        card = by_host[host]
        attempts = _attempts(card["jobs"])
        # Once a host's real run has succeeded, that is the outcome this change has on it. A
        # later retry (appended after a Done click) may fail with "site already exists" simply
        # because it re-ran work already done; it must not turn a finished host red or offer
        # another Done. Only an unfinished host shows its latest attempt.
        applied = _applied_attempt(attempts)
        visible = [applied] if applied else attempts
        attempt = visible[-1] if visible else {"preview": None, "apply": None}
        preview_row, apply_row = attempt.get("preview"), attempt.get("apply")
        steps_row = _steps_row(visible) or card["result_row"] or apply_row or preview_row
        busy = any(row["status"] in ("queued", "running") for row in card["jobs"])
        live = next((row for row in reversed(card["jobs"])
                     if row["status"] in ("queued", "running")), None)
        steps = steps_for(steps_row, change, config) if steps_row else []
        failed_rows = _failure_rows(attempt)
        retry = (not busy and not _step_acts(steps)
                 and any(row["kind"] != "adopt" for row in failed_rows))
        state = _card_state(preview_row, apply_row, card["adopt"])
        # The page may only promise Done where it draws one: an unregistered name is fixed by the
        # step's Register button, and a stopped chain whose step has no action of its own gets the
        # Done on this card.
        if retry:
            state += (" Fix that step, then press Done to run the check and the change again.")
        cards.append({
            "host": host, "busy": busy, "steps_row": steps_row,
            "row": live or steps_row or (card["jobs"][-1] if card["jobs"] else None),
            # The adopt sentence is about the *copy*, not the change: it may say "press Done" while
            # the re-armed chain behind it is already running. So it only wins while the real run has
            # not started or is waiting behind it — otherwise the card reports the run.
            "state": state,
            "steps": steps,
            "failed": bool(failed_rows),
            # A failed chain can be run again from here — but only the chain (a failed `adopt` is a
            # copy of the acme-dns registration, which a re-run would not retry), and only when the
            # page has no better action of its own. An unregistered name is fixed by the Register
            # button on the step, not by pressing Done and watching the same check fail again.
            "retry": retry,
            "error": _failure(failed_rows),
            "fix": _fix(failed_rows, change),
            "succeeded": bool(apply_row and apply_row["status"] == "succeeded"),
        })
    return cards


def _step_acts(steps: list[dict]) -> bool:
    """True when a step already offers the operator an action: Register, or its own Done."""
    return any(step.get("register") or (step["kind"] == "user" and step["state"] != "pending")
               for step in steps)


def _card_state(preview: dict | None, apply_row: dict | None, adopt_row: dict | None) -> str:
    run_state = _run_state(preview, apply_row)
    adopt_state = _adopt_state(adopt_row)
    if not adopt_state:
        return run_state
    if apply_row is None or apply_row["status"] in ("queued", "cancelled"):
        return adopt_state
    return run_state


@router.get("/changes/{group}", response_class=HTMLResponse)
async def change_page(request: Request, group: str):
    principal = auth.require_user(request)
    _uuid_or_404(group, "change group")
    pool = request.app.state.pool
    rows = await _group_jobs(pool, group)
    if not rows:
        raise HTTPException(status_code=404, detail="no such change group")
    config: Config = request.app.state.config
    change = _stored_change(rows)
    cards = _cards(rows, change, config)
    # One DNS task for the change, above all host cards. The per-host cards keep only the work
    # that is actually specific to that API server (certificate, vhost, test, reload, probe).
    dns_step = group_prereqs([step for card in cards for step in card["steps"]])
    for card in cards:
        card["steps"] = [step for step in card["steps"] if step["key"] != "prereqs"]
    pending = any(row["status"] in ("queued", "running") for row in rows)
    # Everything finished on every host: the change is over, so send the operator to what it made.
    done_url = ""
    if not pending and cards and all(card["succeeded"] for card in cards):
        site_key = _site_key(change)
        if not site_key and change.action == "extract-block":
            # The new site's name is the one the helper chose (the block's primary), so it is only
            # known once the run has a result.
            for card in cards:
                site_key = ((card.get("steps_row") or {}).get("result") or {}).get("new_site") or ""
                if site_key:
                    break
        if site_key:
            done_url = "/sites/%s" % site_key
    return _render(request, "change.html", {
        "group": group, "cards": cards, "change": change, "dns_step": dns_step,
        "apply_title": "Register" if change.action == "register" else "Apply",
        "stepped_up": principal.stepped_up if principal else False,
        "pending": pending, "done_url": done_url,
        "crumbs_here": "run",
    })


def _site_key(change: ChangeRequest) -> str:
    """The site page this change belongs to, for the redirect once it finishes."""
    if change.action in ("add-block", "add-names", "remove-names", "issue-cert", "edit-block",
                         "lift-shared", "disable", "enable", "restore"):
        return change.site or ""
    if change.action == "add" and change.names:
        return change.names[0]
    return ""


@router.post("/changes/{group}/recheck")
async def change_recheck(request: Request, group: str):
    """'Done' on a step that needs the operator: resume the change on unfinished hosts.

    Only hosts without a successful real run get a new check and run. Re-running `add` on a host
    that already applied it would fail with "site already exists" and block the host that still
    needs the change. The step-up window is normally still open from Begin Process, so this
    usually costs no code.
    """
    principal = auth.require_user(request)
    _uuid_or_404(group, "change group")
    pool = request.app.state.pool
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    rows = await _group_jobs(pool, group)
    if not rows:
        raise HTTPException(status_code=404, detail="no such change group")
    request_obj = _stored_change(rows)
    config: Config = request.app.state.config
    hosts = _pending_hosts(rows, config)
    await auth.audit(request, "change.recheck",
                     detail={"group": group, "action": request_obj.action,
                             "names": request_obj.names, "hosts": hosts})
    if not hosts:
        # Every selected host already applied this request. Re-arming `add` would only fail with
        # "site already exists"; there is nothing left to check.
        return RedirectResponse("/changes/%s" % group, status_code=303)
    return await _start_run(request, request_obj, hosts, group=group)


def _unregistered(rows: list[dict], hosts: list[str] | None = None) -> list[str]:
    """The names the pending hosts' dry runs reported as having no acme-dns registration."""
    only = set(hosts) if hosts is not None else None
    names: list[str] = []
    for row in rows:
        if only is not None and row.get("host") not in only:
            continue
        result = row.get("result") or {}
        for prereq in (result.get("prereqs") or []):
            name = prereq.get("name")
            if (prereq.get("required", True) and not prereq.get("registered")
                    and name and name not in names):
                names.append(name)
    return names


@router.post("/changes/{group}/register")
async def change_register(request: Request, group: str):
    """Register the names this step is waiting for — inline, then check again.

    Three things happen, in this order, because a registration is one account for the whole cluster:

    1. a name this cluster already knows is *adopted* here, from the sealed row;
    2. a name nobody has registered is registered here, `--share` so the credentials come back;
    3. every other *unfinished* host gets an `adopt` job, chained before the new dry runs, so it
       ends up with the same account instead of a second one with a different CNAME target.

    The synchronous part is what keeps it inline: the CNAME target exists by the time the page comes
    back, so the record appears inside the step instead of on another page.
    """
    principal = auth.require_user(request)
    _uuid_or_404(group, "change group")
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    pool = request.app.state.pool
    config: Config = request.app.state.config
    rows = await _group_jobs(pool, group)
    if not rows:
        raise HTTPException(status_code=404, detail="no such change group")
    change = _stored_change(rows)
    # A host that already applied this change keeps its registration; re-running `add` there
    # would only collide with the site file it wrote. Only the unfinished hosts need the account
    # and the next check.
    hosts = _pending_hosts(rows, config)
    if not hosts:
        raise HTTPException(status_code=409,
                            detail="every host in this change has already applied it")
    # The click can land on any console behind the LB, including one that is not part of the
    # change. That is fine: the registration is done here, the credentials are sealed in the
    # shared database, and an `adopt` job is queued for every *other* pending host — which is all
    # of them when this host is outside it (VERIFY A9). Refusing would leave a user behind one LB
    # address with no way to finish.
    names = _unregistered(rows, hosts)
    if not names:
        raise HTTPException(status_code=409,
                            detail="every name on this change is already registered")

    shared = await acmereg.load(pool, config.secret_key, names)
    known = [name for name in names if name in shared]
    fresh = [name for name in names if name not in shared]

    if known:
        adopt = ChangeRequest(action="register-adopt", names=known)
        run = await helper.run(config, helper_argv(adopt, config.helper, dry_run=False),
                               timeout=90, stdin=acmereg.as_stdin(
                                   {name: shared[name] for name in known}))
        if not (run.result or {}).get("ok"):
            raise HTTPException(status_code=502, detail=_helper_message(run, "adoption failed"))

    if fresh:
        register = ChangeRequest(action="register", names=fresh, share=True)
        run = await helper.run(config, helper_argv(register, config.helper, dry_run=False),
                               timeout=90)
        result = run.result or {}
        if not result.get("ok"):
            message = _helper_message(run, "the registration call failed")
            await auth.audit(request, "change.register", ok=False,
                             detail={"group": group, "names": fresh, "error": message})
            code = (result.get("error") or {}).get("code")
            if code == "busy":
                raise HTTPException(status_code=409,
                                    detail="the helper is busy on this host — try again in a moment")
            raise HTTPException(status_code=502, detail=message)
        payloads = {row["name"]: row["registration"] for row in (result.get("names") or [])
                    if row.get("registration")}
        if not payloads:
            raise HTTPException(status_code=502,
                                detail="the helper did not return the registration")
        for name, payload in payloads.items():
            await acmereg.save(pool, config.secret_key, name, payload, principal.id)

    # Copy the account to the other unfinished hosts; the chain starts after those jobs.
    elsewhere = [host for host in hosts if host != config.host_id]
    adopt_last = None
    for host in elsewhere:
        adopt_last = await jobs.enqueue(
            pool, group_id=group, source_group=None, host=host, user_id=principal.id,
            kind="adopt", request=ChangeRequest(action="register-adopt", names=names),
            depends_on=adopt_last)
    await auth.audit(request, "change.register",
                     detail={"group": group, "names": names, "registered_here": fresh,
                             "adopted_here": known, "copied_to": elsewhere})
    return await _start_run(request, change, hosts, after=adopt_last, group=group)


def _helper_message(run, fallback: str) -> str:
    return ((run.result or {}).get("error") or {}).get("message") or run.error or fallback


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
    _uuid_or_404(job_id)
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


async def _stream_events(request: Request, job_id: str):
    """The SSE body: new lines as they appear, then the status, until the job ends.

    `sent` is the text already sent rather than a length. The stored tail is capped
    (`jobs.TAIL_CHARS`), so once a job's output passes the cap its length stops growing and a
    length comparison would silently stop sending lines — the window rolls instead, and the browser
    is told to replace what it shows.
    """
    sent = ""
    for _ in range(1800):
        if await request.is_disconnected():
            break
        state = await jobs.tail(request.app, job_id)
        output = state["output"]
        if output != sent:
            if output.startswith(sent):
                for line in output[len(sent):].splitlines():
                    yield "data: %s\n\n" % json.dumps({"line": line})
            else:
                yield "data: %s\n\n" % json.dumps({"reset": True, "text": output})
            sent = output
        yield "data: %s\n\n" % json.dumps({"status": state["status"]})
        if state["status"] in ("succeeded", "failed", "cancelled"):
            break
        await asyncio.sleep(1.0)


@router.get("/jobs/{job_id}/stream")
async def job_stream(request: Request, job_id: str):
    auth.require_user(request)
    _uuid_or_404(job_id)
    return StreamingResponse(_stream_events(request, job_id), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})


@router.post("/jobs/{job_id}/cancel")
async def job_cancel(request: Request, job_id: str):
    principal = auth.require_user(request)
    _uuid_or_404(job_id)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    ok = await jobs.cancel_queued(request.app, job_id)
    await auth.audit(request, "job.cancelled", ok=ok, detail={"job": job_id})
    if not ok:
        raise HTTPException(status_code=409, detail="only a queued job can be cancelled")
    return RedirectResponse("/jobs/%s" % job_id, status_code=303)
