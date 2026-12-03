"""The preview timeline: one host's sequence, step by step, with the commands that run.

Built from the job row (status, output, result) and the stored change request, so the same page
works before a job has run — every step pending — and after it, when each step carries what
happened. The command lines are reconstructed from the **helper's own** `Context`, so the page
shows the binaries and the hook the helper will really use rather than a copy of the defaults.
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
    "site_exists": "prereqs",
    "certbot_failed": "cert",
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
}

TITLES = {
    "prereqs": "Check the DNS prerequisites",
    "cert": "Issue or reuse the certificate",
    "vhost": "Write the vhost",
    "test": "Test the configuration",
    "reload": "Reload nginx",
    "probe": "Probe every name on this host",
    "check": "Check what is already registered",
    "register": "Register with acme-dns",
    "cname": "Create the CNAME at the DNS provider",
}


def _context(config: Config):
    """The helper's own view of its binaries and hooks (no files read, env defaults only)."""
    module = vhostrender.helper_module(config)
    return module.Context(dict(os.environ))


def _step(key: str, *, title: str = "", state: str = "pending", manual: bool = False,
          summary: str = "", rows: list | None = None, lines: list | None = None,
          body: str = "", note: str = "", register: list | None = None) -> dict:
    return {"key": key, "title": title or TITLES.get(key, key), "state": state,
            "manual": manual, "summary": summary, "rows": rows or [], "lines": lines or [],
            "body": body, "note": note, "register": register or []}


def _prereqs(context, result: dict, request: ChangeRequest) -> dict:
    prereqs = result.get("prereqs") or []
    needed = [p for p in prereqs if p.get("required", True)]
    blocked = [p for p in needed if not p.get("registered") or not p.get("cname_ok")]
    rows = []
    for p in needed:
        rows.append(("%s — registered" % p.get("name", "?"),
                     "yes" if p.get("registered") else "NO"))
        rows.append(("%s — CNAME" % p.get("name", "?"),
                     ("ok → %s" % p.get("cname_target")) if p.get("cname_ok")
                     else "missing → %s" % (p.get("cname_target") or "?")))
    lines = []
    for p in blocked:
        if not p.get("registered"):
            lines.append("sudo nginx-add-proxy prepare %s" % p.get("name"))
    records = [{"name": "_acme-challenge.%s" % p.get("name"),
                "target": p.get("cname_target") or "<the acme-dns fulldomain>"}
               for p in blocked]
    if not prereqs:
        return _step("prereqs", summary="No name on this change needs a new DNS record "
                                       "(every name is registered and its CNAME resolves).")
    if blocked:
        return _step("prereqs", state="manual", manual=True,
                     summary="%d of %d names are not ready. This needs you, before Apply."
                             % (len(blocked), len(needed)),
                     rows=rows, lines=lines,
                     note="Create the CNAME at the DNS provider, then wait for it to resolve "
                          "on both hosts before applying. A name with no registration at all "
                          "can be registered from here.",
                     body="\n".join("%s  CNAME  %s" % (r["name"], r["target"]) for r in records),
                     register=[p.get("name") for p in blocked if not p.get("registered")])
    return _step("prereqs", state="ok", summary="Every name is registered and its CNAME resolves.",
                 rows=rows)


def _cert(context, config: Config, result: dict, request: ChangeRequest) -> dict:
    cert = result.get("cert") or {}
    mode = cert.get("mode") or ("issue" if request.action == "add" else "expand")
    cert_name = cert.get("cert_name") or (request.names[0] if request.names else "")
    names = (result.get("names") or {}).get("after") or list(request.names)
    rows = [("mode", mode), ("lineage", cert_name), ("covers", ", ".join(names))]
    if mode in ("reuse", "covered"):
        return _step("cert", state="ok", manual=False,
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
    return _step("cert", state="ok", summary="%s the lineage %s so it covers every name."
                 % ("Expand" if mode == "expand" else "Issue", cert_name),
                 rows=rows, lines=[" ".join(argv)],
                 note="Run by the helper; the deploy hook reloads nginx from inside certbot.")


def _vhost(result: dict, request: ChangeRequest) -> dict:
    vhost = result.get("vhost") or {}
    path = vhost.get("path") or ""
    diff = vhost.get("diff") or ""
    action = vhost.get("action") or "create"
    if request.action == "issue-cert" and not path:
        return _step("vhost", state="skipped",
                     summary="No file changes: this only issues a certificate.")
    return _step("vhost", state="ok",
                 summary="%s %s" % ("Create" if action == "create" else "Update", path),
                 rows=[("path", path), ("action", action)], body=diff)


def _after(result: dict, context) -> list[dict]:
    test = result.get("nginx_test") or {}
    reload = result.get("reload") or {}
    probes = result.get("probes") or []
    archived = result.get("archived") or ""
    out = [
        _step("test", state="ok" if test.get("ok") else ("fail" if test else "pending"),
              summary="The gate: a rejected config is rolled back and nginx is not reloaded.",
              lines=[" ".join(list(getattr(context, "nginx", ["nginx"])) + ["-t"])],
              body=(test.get("output") or "").strip(),
              note=("The previous file is archived at %s" % archived) if archived else ""),
        _step("reload", state="ok" if reload.get("ok") else ("fail" if reload else "pending"),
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
        out.append(_step("probe", state="ok", summary="Fetched from this host's own nginx "
                          "through 127.0.0.1, so a DNS mistake cannot hide a broken vhost.",
                         rows=rows, lines=lines))
    else:
        out.append(_step("probe", summary="Every name is fetched from this host's nginx "
                                          "through 127.0.0.1."))
    return out


def _register_steps(result: dict, request: ChangeRequest, context) -> list[dict]:
    """The timeline for a registration: check, call acme-dns, then the record you create."""
    rows = result.get("names") or []
    names = rows or [{"name": n, "cname": "_acme-challenge." + n, "target": ""}
                     for n in request.names]
    pending = [row for row in names if not row.get("already_registered") and not row.get("target")]
    steps = [_step("check", state="ok",
                   summary="A registered name already has its CNAME target; nothing is called "
                           "for it again.",
                   rows=[(row.get("name", "?"),
                          ("registered → %s" % row["target"]) if row.get("target")
                          else "not registered") for row in names])]
    steps.append(_step(
        "register", state="manual" if pending else "ok", manual=False,
        summary=("%d name(s) would be registered" % len(pending)) if pending
                else "Every name is already registered.",
        lines=["POST %s   (once per new name)"
               % getattr(context, "acme_register_url", "https://auth.acme-dns.io/register")],
        note="Writes only registrations.json on that host — atomically, 0600, with one backup. "
             "No nginx change, no certificate, no reload."))
    steps.append(_step(
        "cname", state="manual", manual=True,
        summary="Create one record per name at the DNS provider; that is the only step the "
                "console cannot do.",
        body="\n".join("%s  CNAME  %s" % (row.get("cname"), row.get("target") or "<target>")
                       for row in names)))
    return steps


def steps_for(row: dict, request: ChangeRequest, config: Config) -> list[dict]:
    result = row.get("result") or {}
    if not isinstance(result, dict):
        result = {}
    context = _context(config)
    if request.action == "register":
        steps = _register_steps(result, request, context)
        error = result.get("error") or {}
        if (error or {}).get("code") in ("acme_dns_failed", "registrations_missing"):
            steps[1]["state"] = "fail"
            steps[2]["state"] = "skipped"
        if not row.get("result") and row.get("status") in ("queued", "running"):
            for step in steps:
                step["state"] = "pending"
        return steps
    error = result.get("error") or {}
    failed_step = FAILURE_STEP.get((error or {}).get("code") or "")
    steps = [_prereqs(context, result, request), _cert(context, config, result, request)]
    if request.action != "issue-cert":
        steps.append(_vhost(result, request))
    steps += _after(result, context)
    if failed_step:
        seen = False
        for step in steps:
            if step["key"] == failed_step:
                step["state"] = "fail"
                seen = True
            elif seen:
                step["state"] = "skipped"
    if not row.get("result") and row.get("status") in ("queued", "running"):
        for step in steps:
            step["state"] = "pending"
    return steps
