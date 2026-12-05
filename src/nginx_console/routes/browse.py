"""The browsing surface: overview, sites, one site, domains, search.

Shaped after a hosting dashboard: a global switcher and search in the shell, a project
page per site that lists its server blocks and every domain on them, and one flat
domains table across both hosts.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import auth, viewmodel

router = APIRouter()


def _expiry_key(row):
    """Soonest expiry first, then alphabetical. No certificate at all sorts last."""
    if row["days_left"] is None:
        return (1, 0, row["domain"])
    return (0, row["days_left"], row["domain"])


def _group_domains(rows) -> list[dict]:
    """One row per domain, with a per-host coverage mark (REVIEW §6: two hosts doubled every row)."""
    groups: dict[str, dict] = {}
    for row in rows:
        group = groups.setdefault(row.domain, {
            "domain": row.domain, "site_key": row.site_key, "site_label": row.site_label,
            "covered_by": None, "days_left": None, "hosts": []})
        group["hosts"].append({"host": row.host, "covered_by": row.covered_by})
        if row.covered_by and (
                group["covered_by"] is None
                or (row.days_left is not None
                    and (group["days_left"] is None or row.days_left < group["days_left"]))):
            group["covered_by"] = row.covered_by
            group["days_left"] = row.days_left
    for group in groups.values():
        group["hosts"].sort(key=lambda item: item["host"])
        group["uncovered_hosts"] = [item["host"] for item in group["hosts"]
                                    if not item["covered_by"]]
    return sorted(groups.values(), key=_expiry_key)


async def build_model(request: Request) -> viewmodel.Model:
    return await viewmodel.load(request.app)


def _render(request: Request, name: str, model: viewmodel.Model, context: dict,
            status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    payload = {"principal": principal,
               "tz_mode": getattr(request.state, "tz_mode", "local"),
               "nav_sites": model.nav_sites(),
               "counts": model.counts}
    payload.update(context)
    return request.app.state.templates.TemplateResponse(request, name, payload,
                                                       status_code=status_code)


@router.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    """One page: the numbers, the sites and the domains, each with a filter."""
    auth.require_user(request)
    model = await build_model(request)
    site_query = (request.query_params.get("site") or "").strip()
    domain_query = (request.query_params.get("domain") or "").strip()

    sites = model.sites
    if site_query:
        needle = site_query.lower()
        sites = [site for site in sites
                 if needle in site.label.lower() or needle in site.file.lower()
                 or any(needle in name for name in site.names)]

    domains = model.domains
    if domain_query:
        needle = domain_query.lower()
        domains = [row for row in domains
                   if needle in row.domain.lower() or needle in row.site_label.lower()]
    # One row per domain, not per (domain, host): two hosts used to double the whole table.
    domains = _group_domains(domains)

    return _render(request, "overview.html", model, {
        "model": model, "alerts": model.alerts,
        "sites": sites, "domains": domains,
        "domain_total": len({row.domain for row in model.domains}),
        "site_query": site_query, "domain_query": domain_query,
        "open_rename": request.query_params.get("rename"),
        "open_help": request.query_params.get("help"),
    })


async def render_site(request: Request, site_key: str, *, open_add: str | bool | None = None,
                      add_error: str | None = None, add_form: dict | None = None,
                      open_block: bool = False, block_error: str | None = None,
                      block_form: dict | None = None, open_extract: str | bool | None = None,
                      extract_error: str | None = None, open_lift: bool = False,
                      lift_error: str | None = None, open_edit: str | bool | None = None,
                      edit_error: str | None = None, open_disable: bool = False,
                      disable_error: str | None = None, open_enable: bool = False,
                      enable_error: str | None = None, open_restore: str | None = None,
                      restore_host: str | None = None, restore_error: str | None = None,
                      open_remove: str | bool | None = None, remove_error: str | None = None,
                      remove_form: dict | None = None, status_code: int = 200):
    """The site page, also used when one of its dialogs comes back with an error."""
    model = await viewmodel.load(request.app)
    site = model.site(site_key)
    if site is None:
        raise HTTPException(status_code=404, detail="no site called %r" % site_key)
    domains = [row for row in model.domains if row.site_key == site_key]
    # Newest first: a managed change appends a new name at the end of its `server_name` and a new
    # block at the end of the file, so "later in the file" is the closest thing to "added later" the
    # data holds. Name position leads, block position breaks the tie — so a name you just added is
    # the first row, and a block you just added comes before the older blocks' names.
    order = {}
    for host, blocks in site.blocks.items():
        for block_index, block in enumerate(blocks):
            for name_index, name in enumerate(block.names):
                order.setdefault((name, host), (name_index, block_index))
    far = (-1 << 16, -1 << 16)
    domains.sort(key=lambda row: tuple(-n for n in order.get((row.domain, row.host), far)))
    open_add = _open_block_name(site, open_add, add_form)
    attention = _domains_needing_attention(site, domains)
    return _render(request, "site.html", model, {
        "site": site, "domains": domains, "attention": attention,
        "domain_total": len(domains), "crumbs_here": site.label,
        "open_add": open_add, "add_error": add_error, "add_form": add_form or {},
        "open_block": open_block, "block_error": block_error,
        "block_form": block_form or {}, "upstreams": request.app.state.config.upstream_hosts,
        "open_issue": request.query_params.get("issue"),
        "open_extract": open_extract if open_extract is not None
        else request.query_params.get("extract"),
        "extract_error": extract_error,
        "open_lift": open_lift or bool(request.query_params.get("lift")),
        "lift_error": lift_error,
        "open_edit": open_edit if open_edit is not None
        else request.query_params.get("edit"),
        "edit_error": edit_error,
        "open_disable": open_disable or bool(request.query_params.get("disable")),
        "disable_error": disable_error,
        "open_enable": open_enable or bool(request.query_params.get("enable")),
        "enable_error": enable_error,
        "open_restore": open_restore if open_restore is not None
        else request.query_params.get("restore"),
        "restore_host": restore_host or request.query_params.get("host"),
        "restore_error": restore_error,
        "open_remove": _open_block_name(site, open_remove, remove_form),
        "remove_error": remove_error, "remove_form": remove_form or {},
        "open_rename": request.query_params.get("rename"),
        "open_cli": request.query_params.get("cli"),
    }, status_code=status_code)


def _open_block_name(site, wanted, form: dict | None) -> str | None:
    """Which block's dialog should be open: a block name, or the first one for ?add=1."""
    if form and form.get("block"):
        return str(form["block"])
    if not wanted:
        return None
    if wanted is True or str(wanted) == "1":
        return site.managed_blocks[0]["block"] if site.managed_blocks else None
    return str(wanted)


@router.get("/sites/{site_key}", response_class=HTMLResponse)
async def site_detail(request: Request, site_key: str):
    auth.require_user(request)
    return await render_site(request, site_key,
                             open_add=request.query_params.get("add"),
                             open_block=request.query_params.get("addblock") == "1")

@router.get("/search", response_class=HTMLResponse)
async def search(request: Request):
    auth.require_user(request)
    model = await build_model(request)
    query = (request.query_params.get("q") or "").strip()
    results = model.search(query)
    return _render(request, "search.html", model, {"model": model, "q": query,
                                                   "results": results})

ATTENTION_DAYS = 30


def _domains_needing_attention(site, domains) -> list:
    """The rows worth acting on, by the same rule the block cards use.

    A name is here when *its own block's* certificate does not cover it (including a block with no
    certificate, and a certificate file that is missing), or when it expires within 30 days. Names
    that are covered and in date are deliberately not listed: the block cards already say they are
    fine, and repeating them buried the ones that need fixing.
    """
    by_name: dict[str, list] = {}
    for row in domains:
        by_name.setdefault(row.domain, []).append(row)
    uncovered: set[str] = set()
    shared: set[str] = set()
    deciding: dict[str, dict] = {}
    rows: list = []
    for block in site.managed_blocks:
        covered = set(block.get("not_covered") or [])
        cert_ok = bool(block.get("cert_name")) and block.get("cert_present", True)
        for name in block.get("names") or []:
            if not viewmodel.is_domain_name(name):
                continue
            matched = by_name.get(name) or []
            if name in covered or not cert_ok:
                uncovered.add(name)
                deciding.setdefault(name, block)
                if block.get("shared_with"):
                    shared.add(name)
                rows.extend(matched)
                continue
            rows.extend(row for row in matched
                        if row.days_left is not None and row.days_left < ATTENTION_DAYS)
    unique: list = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        key = (row.domain, row.host)
        if key not in seen:
            seen.add(key)
            # `uncovered` comes from the block, not from "some lineage covers the name": a site-level
            # check would report a name as covered by a lineage its block does not use.
            owner = deciding.get(row.domain) or {}
            unique.append({"row": row, "uncovered": row.domain in uncovered,
                           "shared": row.domain in shared,
                           # No certificate lines, or a shared lineage: `issue-cert` would refuse.
                           "can_issue": bool(owner.get("cert_name")) and not owner.get("shared_with")})
    # One row per domain with a per-host mark: two hosts used to double the attention table too.
    grouped: dict[str, dict] = {}
    for item in unique:
        name = item["row"].domain
        entry = grouped.setdefault(name, {"row": item["row"], "hosts": [], "uncovered": False,
                                          "shared": False, "can_issue": False,
                                          "uncovered_seen": False})
        entry["hosts"].append({"host": item["row"].host, "uncovered": item["uncovered"]})
        entry["uncovered"] = entry["uncovered"] or item["uncovered"]
        entry["shared"] = entry["shared"] or item["shared"]
        entry["can_issue"] = entry["can_issue"] or item["can_issue"]
        if item["uncovered"] and not entry["uncovered_seen"]:
            entry["row"] = item["row"]  # the verdict row for expiry/issue is the uncovered one
            entry["uncovered_seen"] = True
    result = list(grouped.values())
    for entry in result:
        entry["hosts"].sort(key=lambda item: item["host"])
        entry.pop("uncovered_seen", None)
    result.sort(key=lambda entry: (0 if entry["uncovered"] else 1,
                                   entry["row"].days_left
                                   if entry["row"].days_left is not None else 10 ** 6,
                                   entry["row"].domain))
    return result
