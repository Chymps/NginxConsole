"""The run timeline: one host's steps, what each one runs, and whether it needs you.

Two independent facts per step, because the page used to conflate them and ended up with labels
nobody could read:

- **kind** — `auto` (the helper runs it) or `user` (only the operator can: a DNS record).
- **state** — `pending` (not started), `done`, `failed`, `skipped` (an earlier step failed), or
  `waiting` (a user step that is blocking the run).

`mark` is what the page draws: a number while it has not started, the kind's icon while it is
active or waiting, a green tick when done, a fast-forward when skipped.
"""
from __future__ import annotations

import os

from . import vhostrender
from .config import Config
from .validate import ChangeRequest

# Which step a helper failure belongs to, so the timeline points at the right row.
FAILURE_STEP = {
    "prereq_missing": "prereqs",
    "nothing_to_add": "prereqs",
    "nothing_to_issue": "prereqs",
    "name_in_use": "prereqs",
    "site_exists": "vhost",
    "block_not_found": "extract",
    "shared_definition": "extract",
    "nothing_to_lift": "lift",
    "include_missing": "lift",
    "already_global": "lift",
    "site_missing": "extract",
    "certbot_failed": "cert",
    "hook_missing": "cert",
    "lineage_conflict": "cert",
    "cert_not_owned": "cert",
    "nginx_test_failed": "test",
    "reload_failed": "reload",
    "acme_dns_failed": "register",
    "registrations_missing": "register",
    "not_managed": "vhost",
    "block_required": "vhost",
    "no_such_block": "vhost",
    "block_exists": "vhost",
    "site_disabled": "vhost",
    "already_disabled": "vhost",
    "already_enabled": "vhost",
    "archive_missing": "vhost",
    "archive_not_for_site": "vhost",
    "archive_outside": "vhost",
    "archive_unreadable": "vhost",
    "invalid_archive": "vhost",
}

# Some DNS panels append the zone to their host field. Pasting the full name there turns
# _acme-challenge.<name> into _acme-challenge.<name>.<zone>, which no resolver will ever ask for.
CNAME_NAME_HINT = (" If your provider appends the zone to the host field, enter only the part "
                   "before it — the saved name must be exactly the one listed.")

TITLES = {
    "prereqs": "Add the DNS record",
    "cert": "Issue or reuse the certificate",
    "vhost": "Write the vhost",
    "test": "Test the configuration",
    "reload": "Reload nginx",
    "extract": "Move the block into its own file",
    "lift": "Lift the shared directives into conf.d",
    "probe": "Probe every name on this host",
    "check": "Check what is already registered",
    "register": "Register with acme-dns",
    "cname": "Add the DNS record",
}

MARK_TITLES = {
    "done": "Done",
    "skipped": "Skipped — an earlier step failed",
    "user": "Your step: the console cannot do this one",
    "robot": "The console runs this step",
    "number": "Not started yet",
}


def _context(config: Config):
    """The helper's own view of its binaries and hooks (no files read, env defaults only)."""
    module = vhostrender.helper_module(config)
    return module.Context(dict(os.environ))


def _step(key: str, *, title: str = "", kind: str = "auto", state: str = "pending",
          summary: str = "", rows: list | None = None, lines: list | None = None,
          body: str = "", note: str = "", register: list | None = None,
          records: list | None = None, table: dict | None = None) -> dict:
    return {"key": key, "title": title or TITLES.get(key, key), "kind": kind, "state": state,
            "summary": summary, "rows": rows or [], "lines": lines or [], "body": body,
            "note": note, "register": register or [], "records": records or [],
            "table": table or {}}


def _mark(step: dict) -> None:
    """Fill in what the badge shows: done and skipped trump the kind; pending is a number."""
    if step["state"] == "done":
        step["mark"] = "done"
    elif step["state"] == "skipped":
        step["mark"] = "skipped"
    elif step["kind"] == "user":
        step["mark"] = "user"
    elif step["state"] == "pending":
        step["mark"] = "number"
    else:
        step["mark"] = "robot"
    step["mark_title"] = MARK_TITLES[step["mark"]]


def decorate(steps: list[dict]) -> list[dict]:
    for step in steps:
        _mark(step)
    return steps


def _prereq_check_was_expected(request: ChangeRequest, result: dict,
                                plan: dict | None) -> bool:
    """Whether this change needs an acme-dns check, as far as its result or plan can say."""
    cert = result.get("cert") or (plan or {}).get("cert") or {}
    mode = cert.get("mode")
    if mode in ("issue", "expand"):
        return True
    if mode in ("reuse", "covered", "none", "keep"):
        return False
    if getattr(request, "no_cert", False):
        return False
    if request.action == "extract-block":
        return not getattr(request, "keep_cert", False)
    return request.action in ("add", "add-names", "add-block", "issue-cert")


def _prereqs(context, result: dict, request: ChangeRequest, plan: dict | None = None) -> dict:
    prereqs = result.get("prereqs") or []
    needed = [p for p in prereqs if p.get("required", True)]
    blocked = [p for p in needed if not p.get("registered") or not p.get("cname_ok")]
    if not prereqs and not result and plan is not None:
        # The review page runs before the dry run, so nothing has been checked yet. Saying "every
        # name already has a registration" there was a claim the page could not make (and it was
        # wrong for every new name).
        return _step("prereqs", kind="auto", state="pending",
                     summary="The dry run checks each name's registration and CNAME before anything "
                             "is written.")
    # One row per name, because the two facts are different questions: "is there an acme-dns
    # account for it" and "does its record resolve". Both are needed and either can be missing.
    table = {
        "columns": ["Name", "acme-dns registration", "CNAME"],
        "rows": [[
            {"text": p.get("name") or "?"},
            {"text": "registered" if p.get("registered") else "not registered",
             "tone": "ok" if p.get("registered") else "bad"},
            {"text": ("ok" if p.get("cname_ok") else
                      "DNS check unavailable" if p.get("cname_check") == "unavailable" else
                      "no DNS entry found"),
             "tone": "ok" if p.get("cname_ok") else "bad"},
        ] for p in needed],
    }
    if not prereqs:
        if (result and not result.get("ok", True)
                and _prereq_check_was_expected(request, result, plan)):
            code = ((result.get("error") or {}).get("code") or "")
            if code == "unexpected" or FAILURE_STEP.get(code) == "prereqs":
                # The check crashed before check_prereqs returned its rows. This step's absence
                # of data is not a passing check: saying "every name already has a registration
                # and a resolving CNAME" here hid the CNAME the operator had just registered.
                return _step("prereqs", kind="auto", state="failed",
                             summary="The check stopped before it reported a registration or "
                                     "CNAME — this step is unverified.")
            # A conflict found before the DNS step (for example `site_exists`): the timeline must
            # not blame DNS for a check that never ran.
            return _step("prereqs", kind="auto", state="pending",
                         summary="The dry run stopped before this check reported.")
        return _step("prereqs", kind="auto", state="done" if result else "pending",
                     summary="Every name already has a registration and a resolving CNAME.")
    if blocked:
        unregistered = [p.get("name") for p in blocked if not p.get("registered")]
        records = [{"name": "_acme-challenge.%s" % p.get("name"),
                    "target": p.get("cname_target") or ""}
                   for p in blocked if p.get("registered")]
        note = ("Register the name here, then create the record it gives you."
                if unregistered else
                "Create the record at the DNS provider, then press Done — the check runs again."
                + CNAME_NAME_HINT)
        return _step("prereqs", kind="user", state="waiting",
                     summary="%d of %d names are not ready yet." % (len(blocked), len(needed)),
                     table=table, note=note, records=records, register=unregistered)
    return _step("prereqs", kind="auto", state="done",
                 summary="Every name is registered and its CNAME resolves.", table=table)


def group_prereqs(host_steps: list[dict]) -> dict | None:
    """One DNS prerequisite for the whole change, folded from every host's prereq step.

    The acme-dns account and the CNAME belong to a *name*, not an API host. The console checks
    the shared CNAME on the first host and tells later hosts it already passed, so the operator
    must see one table, one record and one Register/Done action — not the same task per host.
    Returns None once every host is done (or DNS is not needed), so the run page can show the
    shared step only while it still needs attention.
    """
    steps = [step for step in host_steps if step.get("key") == "prereqs"]
    if not steps:
        return None
    register: list[str] = []
    records: dict[str, dict] = {}
    entries: dict[str, list[tuple[str, str]]] = {}
    for step in steps:
        for name in step.get("register") or []:
            if name not in register:
                register.append(name)
        for rec in step.get("records") or []:
            name = rec.get("name")
            if not name:
                continue
            prior = records.get(name)
            if prior is None or (not prior.get("target") and rec.get("target")):
                records[name] = {"name": name, "target": rec.get("target") or ""}
        for line in (step.get("table") or {}).get("rows") or []:
            if len(line) < 3:
                continue
            name = line[0].get("text") or "?"
            entries.setdefault(name, []).append((line[1].get("text") or "",
                                                  line[2].get("text") or ""))

    rows = []
    for name, host_entries in entries.items():
        registered = bool(host_entries) and all(reg == "registered" for reg, _c in host_entries)
        # A host missing its local credentials reports no CNAME for that reason, not because the
        # shared record is absent; only hosts that have the account contribute a CNAME verdict.
        verdicts = [cname for reg, cname in host_entries if reg == "registered"]
        cname = next((text for text in verdicts if text != "ok"),
                     "ok" if verdicts else "not checked")
        rows.append([
            {"text": name},
            {"text": "registered" if registered else "not registered",
             "tone": "ok" if registered else "bad"},
            {"text": cname, "tone": "ok" if cname == "ok" else "bad"},
        ])

    all_skipped = all(step.get("state") == "skipped" for step in steps)
    needs_operator = bool(register) or any(
        step.get("kind") == "user" and step.get("state") == "waiting" for step in steps)
    failed = [step for step in steps if step.get("state") == "failed"]
    pending = [step for step in steps if step.get("state") == "pending"]
    if all_skipped:
        return None
    if needs_operator:
        state, kind = "waiting", "user"
    elif failed:
        state, kind = "failed", "auto"
    elif pending:
        state, kind = "pending", "auto"
    else:
        return None

    if register:
        summary = ("%d name%s still need%s an acme-dns account — register once and the console "
                   "copies it to every selected host."
                   % (len(register), "" if len(register) == 1 else "s",
                      "s" if len(register) == 1 else ""))
        note = ("Register the missing name%s once here; the console copies the same account to "
                "every selected host." % ("" if len(register) == 1 else "s"))
        if records:
            note += " Create the listed record once at the DNS provider."
    elif state == "waiting":
        summary = ("The CNAME is not ready yet. Create it once and press Done — it is the same "
                   "record for every host.")
        note = ("Create the record once at the DNS provider, then press Done. The same CNAME is "
                "checked for the whole change, not recreated per host." + CNAME_NAME_HINT)
    elif state == "failed":
        summary = next((step.get("summary") for step in failed if step.get("summary")),
                       "The shared DNS check failed — see the host card.")
        note = ""
    else:
        summary = next((step.get("summary") for step in pending if step.get("summary")),
                       "The dry run checks each name's registration and CNAME before anything "
                       "is written.")
        note = ""
    step = _step("prereqs", kind=kind, state=state, summary=summary,
                 table={"columns": ["Name", "acme-dns registration", "CNAME"], "rows": rows},
                 records=list(records.values()), register=register, note=note)
    _mark(step)
    return step


def _cert(context, config: Config, result: dict, request: ChangeRequest,
          plan: dict | None = None) -> dict:
    planned = plan or {}
    cert = result.get("cert") or planned.get("cert") or {}
    if request.action == "extract-block":
        mode = cert.get("mode") or ("keep" if getattr(request, "keep_cert", False) else "issue")
    else:
        mode = cert.get("mode") or ("issue" if request.action == "add" else "expand")
    cert_name = cert.get("cert_name") or (request.names[0] if request.names else "")
    names = result.get("names") or planned.get("names") or {}
    if isinstance(names, dict):
        names = names.get("after") or list(request.names)
    else:
        # A register/adopt result carries a list of name rows; the timeline only needs the names.
        names = [row.get("name") if isinstance(row, dict) else row for row in names] or \
            list(request.names)
    rows = [("mode", mode), ("lineage", cert_name), ("covers", ", ".join(names))]
    if mode in ("reuse", "covered"):
        return _step("cert", state="done" if result else "pending",
                     summary="No certificate call: an existing lineage already covers these names.",
                     rows=rows)
    argv = list(getattr(context, "certbot", ["certbot"])) + [
        "certonly", "--manual", "--preferred-challenges", "dns",
        "--manual-auth-hook", context.acme_hook,
        "--deploy-hook", "systemctl reload nginx", "--non-interactive"]
    if mode == "expand":
        argv.append("--expand")
    argv += ["--cert-name", cert_name]
    for name in names:
        argv += ["-d", name]
    return _step("cert", state="done" if result else "pending",
                 summary="%s the lineage %s so it covers every name."
                         % ("Expand" if mode == "expand" else "Issue", cert_name),
                 rows=rows, lines=[" ".join(argv)])


def _vhost(result: dict, request: ChangeRequest) -> dict:
    vhost = result.get("vhost") or {}
    path = vhost.get("path") or ""
    diff = vhost.get("diff") or ""
    action = vhost.get("action") or ("create" if request.action == "add" else "update")
    summary = vhost.get("summary") or "%s %s" % (
        "Create" if action == "create" else "Update", path)
    return _step("vhost", state="done" if result else "pending",
                 summary=summary, rows=[("path", path), ("action", action)], body=diff)


def _extract(result: dict, request: ChangeRequest) -> dict:
    """What moves where: the new file, and what is left in the old one."""
    removed = result.get("removed") or {}
    vhost = result.get("vhost") or {}
    new_path = vhost.get("path") or ""
    left = removed.get("blocks_after")
    if new_path:
        summary = "The block moves out of %s into %s, byte for byte." % (
            removed.get("path") or request.site, new_path)
    else:
        summary = ("The block moves out of %s into a managed file named after it, byte for byte."
                   % request.site)
    return _step(
        "extract",
        state="done" if result.get("applied") else ("pending" if not result else "done"),
        summary=summary,
        rows=[("new file", new_path), ("old file", removed.get("path") or request.site)],
        body=vhost.get("diff") or "",
        note=("The old file keeps its other blocks and stays enabled."
              if left is None or left else
              "The old file has no server blocks left; it stays valid and enabled."),
        lines=[])


def _after(result: dict, context) -> list[dict]:
    test = result.get("nginx_test") or {}
    reload = result.get("reload") or {}
    probes = result.get("probes") or []
    archived = result.get("archived") or ""
    ran = bool(result)
    out = [
        _step("test", state="done" if (ran and test.get("ok")) else "pending",
              summary="A rejected config is rolled back and nginx is not reloaded.",
              lines=[" ".join(list(getattr(context, "nginx", ["nginx"])) + ["-t"])],
              body=(test.get("output") or "").strip(),
              note=("The previous file is archived at %s" % archived) if archived else ""),
        _step("reload", state="done" if (ran and reload.get("ok")) else "pending",
              summary="A reload, never a restart: other sites keep serving.",
              lines=["systemctl reload nginx"],
              body=(reload.get("output") or "").strip()),
    ]
    if probes:
        rows = [(p.get("name", "?"), "HTTP %s" % p.get("status")) for p in probes]
        lines = [" ".join(list(getattr(context, "curl", ["curl"])) + [
            "-sk", "-o", "/dev/null", "-w", "'%{http_code}'", "--max-time", "8",
            "--resolve", "%s:443:127.0.0.1" % p.get("name"), "https://%s/" % p.get("name")])
            for p in probes]
        out.append(_step("probe", state="done", summary="Fetched from this host's own nginx "
                          "through 127.0.0.1, so a DNS mistake cannot hide a broken vhost.",
                         rows=rows, lines=lines))
    else:
        out.append(_step("probe", summary="Every name is fetched from this host's nginx "
                                          "through 127.0.0.1."))
    return out


def _register_steps(result: dict, request: ChangeRequest, context) -> list[dict]:
    """A registration is two steps of its own: the call, then the record you add."""
    rows = result.get("names") or []
    names = rows or [{"name": n, "cname": "_acme-challenge." + n, "target": ""}
                     for n in request.names]
    pending = [row for row in names if not row.get("already_registered") and not row.get("target")]
    done = bool(result) and not pending
    steps = [_step("register", kind="auto", state="done" if done else "pending",
                   summary=("Every name is already registered." if not pending else
                            "%d name(s) to register with acme-dns." % len(pending)),
                   lines=["POST %s   (once per new name)"
                          % getattr(context, "acme_register_url",
                                    "https://auth.acme-dns.io/register")],
                   note="Writes only registrations.json on that host — atomically, 0600, with "
                        "one backup. No nginx change, no certificate, no reload.")]
    steps.append(_step(
        "cname", kind="user", state="waiting" if done else "pending",
        summary="One record per name, at the DNS provider. That is the only step the console "
                "cannot do.",
        records=[{"name": row.get("cname"),
                  "target": row.get("target") or ""} for row in names],
        note="Create the record, then press Done — the check runs again." + CNAME_NAME_HINT,
        rows=[(row.get("name", "?"), row.get("target") or "not registered") for row in names]))
    return steps


def steps_for(row: dict, request: ChangeRequest, config: Config,
              plan: dict | None = None) -> list[dict]:
    result = row.get("result") or {}
    if not isinstance(result, dict):
        result = {}
    context = _context(config)
    running = not row.get("result") and row.get("status") in ("queued", "running")
    error = (result.get("error") or {})
    code = (error or {}).get("code") or ""

    if request.action == "lift-shared":
        steps = [_lift(result)]
        steps += [step for step in _after(result, context) if step["key"] != "probe"]
        failed = FAILURE_STEP.get(code)
        if failed:
            seen = False
            for step in steps:
                if step["key"] == failed:
                    step["state"] = "failed"
                    seen = True
                elif seen:
                    step["state"] = "skipped"
        if running:
            for step in steps:
                step["state"] = "pending"
        return decorate(steps)

    if request.action in ("edit-block", "disable", "enable", "restore", "remove-names"):
        # No certificate and no DNS: a vhost write (or a sites-enabled link) then the usual gate.
        steps = [_vhost(result, request)]
        steps += [step for step in _after(result, context) if step["key"] != "probe"]
        failed = FAILURE_STEP.get(code)
        if failed:
            seen = False
            for step in steps:
                if step["key"] == failed:
                    step["state"] = "failed"
                    seen = True
                elif seen:
                    step["state"] = "skipped"
        if running:
            for step in steps:
                step["state"] = "pending"
        return decorate(steps)

    if request.action == "add" and getattr(request, "no_cert", False):
        # Proxy only: there is no certificate step, no DNS prerequisite and no HTTPS probe.
        steps = [_vhost(result, request)]
        steps += [step for step in _after(result, context) if step["key"] != "probe"]
        failed = FAILURE_STEP.get(code)
        if failed:
            seen = False
            for step in steps:
                if step["key"] == failed:
                    step["state"] = "failed"
                    seen = True
                elif seen:
                    step["state"] = "skipped"
        if running:
            for step in steps:
                step["state"] = "pending"
        return decorate(steps)

    if request.action == "extract-block":
        # DNS and certificate steps exist only when the new file gets a lineage of its own. When
        # the block already owns one (reuse) or keeps the shared one, both are no-ops and are shown
        # crossed out rather than as a pending issuance plan.
        cert = result.get("cert") or (plan or {}).get("cert") or {}
        mode = cert.get("mode")
        if mode in ("keep", "reuse"):
            prereqs = _step("prereqs", kind="auto", state="skipped",
                            summary="Not needed — the block's certificate moves with it. No DNS "
                                    "record is required.")
        else:
            prereqs = _prereqs(context, result, request, plan)
        cert_step = _cert(context, config, result, request, plan)
        if mode in ("keep", "reuse"):
            cert_step["state"] = "skipped"
            cert_step["summary"] = ("The current certificate stays with the block; no "
                                    "certificate is issued.")
        steps = [prereqs, cert_step, _extract(result, request)]
        steps += _after(result, context)
        failed = FAILURE_STEP.get(code)
        if failed:
            seen = False
            for step in steps:
                if step["key"] == failed:
                    step["state"] = "failed"
                    seen = True
                elif seen:
                    step["state"] = "skipped"
        if running:
            for step in steps:
                if step["state"] != "skipped":
                    step["state"] = "pending"
        return decorate(steps)

    if request.action == "register":
        steps = _register_steps(result, request, context)
        if code in ("acme_dns_failed", "registrations_missing"):
            steps[0]["state"] = "failed"
            steps[1]["state"] = "skipped"
        if running:
            for step in steps:
                step["state"] = "pending"
        return decorate(steps)

    if request.action == "add-names" and getattr(request, "no_cert", False):
        # Names only: the vhost changes, the certificate does not. The site page shows the
        # certbot HTTP-challenge command for the now-uncovered names.
        steps = [_vhost(result, request)] + _after(result, context)
        failed = FAILURE_STEP.get(code)
        if failed:
            seen = False
            for step in steps:
                if step["key"] == failed:
                    step["state"] = "failed"
                    seen = True
                elif seen:
                    step["state"] = "skipped"
        if running:
            for step in steps:
                step["state"] = "pending"
        return decorate(steps)

    steps = [_prereqs(context, result, request, plan), _cert(context, config, result, request, plan)]
    if request.action != "issue-cert":
        steps.append(_vhost(result, request))
    steps += _after(result, context)
    failed = FAILURE_STEP.get(code)
    if failed:
        seen = False
        for step in steps:
            if step["key"] == failed:
                step["state"] = "failed"
                seen = True
            elif seen:
                step["state"] = "skipped"
    if running:
        for step in steps:
            step["state"] = "pending"
    return decorate(steps)

def _lift(result: dict) -> dict:
    """What moves into conf.d, and that it moves once."""
    moved = result.get("moved") or []
    target = (result.get("target_file") or {}).get("path") or ""
    if moved:
        summary = ("%d directive(s) move to %s, where nginx loads them once for every site."
                   % (len(moved), target))
    else:
        summary = "The directives this file defines are already at http level."
    return _step(
        "lift",
        state="done" if result.get("applied") else ("pending" if not result else "done"),
        summary=summary,
        rows=[(item["kind"], item["name"]) for item in moved],
        body=(result.get("target_file") or {}).get("diff") or "",
        note="A pure move: same http scope, one definition, so every block that used them keeps "
             "working. This is a one-time act per directive.",
        lines=[])
