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
    auth.require_user(request)
    model = await build_model(request)
    return _render(request, "overview.html", model, {
        "model": model, "alerts": model.alerts,
        "sites": model.sites[:6],
        "recent": model.domains[:8],
    })


@router.get("/sites", response_class=HTMLResponse)
async def sites(request: Request):
    auth.require_user(request)
    model = await build_model(request)
    query = (request.query_params.get("q") or "").strip()
    rows = model.sites
    if query:
        needle = query.lower()
        rows = [site for site in rows
                if needle in site.label.lower() or needle in site.file.lower()
                or any(needle in name for name in site.names)]
    return _render(request, "sites.html", model, {"model": model, "sites": rows,
                                                  "query": query})


async def render_site(request: Request, site_key: str, *, open_add: bool = False,
                      add_error: str | None = None, add_form: dict | None = None,
                      status_code: int = 200):
    """The site page, also used when the add-names form comes back with an error."""
    model = await viewmodel.load(request.app)
    site = model.site(site_key)
    if site is None:
        raise HTTPException(status_code=404, detail="no site called %r" % site_key)
    domains = [row for row in model.domains if row.site_key == site_key]
    return _render(request, "site.html", model, {
        "site": site, "domains": domains, "crumbs_here": site.label,
        "open_add": open_add, "add_error": add_error, "add_form": add_form or {},
    }, status_code=status_code)


@router.get("/sites/{site_key}", response_class=HTMLResponse)
async def site_detail(request: Request, site_key: str):
    auth.require_user(request)
    return await render_site(request, site_key, open_add=request.query_params.get("add") == "1")


@router.get("/domains", response_class=HTMLResponse)
async def domains(request: Request):
    auth.require_user(request)
    model = await build_model(request)
    query = (request.query_params.get("q") or "").strip()
    host = request.query_params.get("host") or ""
    rows = model.domains
    if query:
        needle = query.lower()
        rows = [row for row in rows if needle in row.domain.lower()
                or needle in row.site_label.lower()]
    if host:
        rows = [row for row in rows if row.host == host]
    return _render(request, "domains.html", model, {"model": model, "rows": rows,
                                                    "query": query, "host": host,
                                                    "hosts": request.app.state.config.hosts})


@router.get("/search", response_class=HTMLResponse)
async def search(request: Request):
    auth.require_user(request)
    model = await build_model(request)
    query = (request.query_params.get("q") or "").strip()
    results = model.search(query)
    return _render(request, "search.html", model, {"model": model, "q": query,
                                                   "results": results})
