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
    if row.days_left is None:
        return (1, 0, row.domain, row.host)
    return (0, row.days_left, row.domain, row.host)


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
    # Every domain is rendered: the filter and the 15-row page are the browser's job. Sorted
    # by expiry because this table is where you look for what is about to break.
    domains = sorted(domains, key=_expiry_key)

    return _render(request, "overview.html", model, {
        "model": model, "alerts": model.alerts,
        "sites": sites, "domains": domains, "domain_total": len(model.domains),
        "site_query": site_query, "domain_query": domain_query,
        "open_rename": request.query_params.get("rename"),
        "open_help": request.query_params.get("help"),
    })


async def render_site(request: Request, site_key: str, *, open_add: str | bool | None = None,
                      add_error: str | None = None, add_form: dict | None = None,
                      open_block: bool = False, block_error: str | None = None,
                      block_form: dict | None = None, open_extract: str | bool | None = None,
                      extract_error: str | None = None, open_lift: bool = False,
                      lift_error: str | None = None, status_code: int = 200):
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
    return _render(request, "site.html", model, {
        "site": site, "domains": domains, "crumbs_here": site.label,
        "open_add": open_add, "add_error": add_error, "add_form": add_form or {},
        "open_block": open_block, "block_error": block_error,
        "block_form": block_form or {}, "upstreams": request.app.state.config.upstream_hosts,
        "open_issue": request.query_params.get("issue"),
        "open_extract": open_extract if open_extract is not None
        else request.query_params.get("extract"),
        "extract_error": extract_error,
        "open_lift": open_lift or bool(request.query_params.get("lift")),
        "lift_error": lift_error,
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
