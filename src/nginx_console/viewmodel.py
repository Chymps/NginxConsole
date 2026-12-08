"""View models: turn two hosts' inventory snapshots into sites, server blocks and domains.

The inventory is per host and per file. A person looking at this console thinks in
projects ("the loyalty site"), blocks ("its 443 block") and domains. This module does
that translation once, so every page agrees on what a site is.
"""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field

from .config import Config


@dataclass
class Block:
    host: str
    listen: str
    names: list[str]
    proxy_pass: str | None
    cert: str | None
    cert_exists: bool
    locations: int
    routes: list[dict] = field(default_factory=list)
    max_body: str | None = None

    @property
    def cert_name(self) -> str:
        path = (self.cert or "").replace("\\", "/")
        parts = path.split("/")
        if "live" in parts and parts.index("live") + 1 < len(parts):
            return parts[parts.index("live") + 1]
        return ""

    @property
    def is_https(self) -> bool:
        return "ssl" in self.listen or self.listen.endswith("443") or "443" in self.listen

    @property
    def kind(self) -> str:
        if self.is_https:
            return "https"
        if self.listen in ("80", "80 default_server"):
            return "http"
        return "other"


@dataclass
class SiteView:
    key: str
    label: str
    file: str
    managed: bool
    hosts: list[str] = field(default_factory=list)
    blocks: dict[str, list[Block]] = field(default_factory=dict)
    names: list[str] = field(default_factory=list)
    upstream: str | None = None
    max_body: str | None = None
    cert_name: str | None = None
    cert_owned: bool = True
    missing_in_cert: list[str] = field(default_factory=list)
    # http-level directives this file defines (log_format, map …): they block a split until lifted
    shared: list[dict] = field(default_factory=list)
    # the same, per host: a lift is per host, so one copy of the file may still define one
    shared_by_host: dict[str, list[dict]] = field(default_factory=dict)
    # the conf.d file a lift writes, per host: {exists, path, included, definitions, raw …}
    shared_files: dict[str, dict] = field(default_factory=dict)
    # "log_format chatserver" -> the blocks of this site that use it
    shared_used_by: dict[str, list[str]] = field(default_factory=dict)
    managed_blocks: list[dict] = field(default_factory=list)
    legacy_suffix: bool = False
    cert_labels: list[str] = field(default_factory=list)
    domain_names: list[str] = field(default_factory=list)
    rename_to: str = ""
    raw_by_host: dict[str, str] = field(default_factory=dict)
    size_by_host: dict[str, int] = field(default_factory=dict)
    truncated_by_host: dict[str, bool] = field(default_factory=dict)
    # A disabled site is out of sites-enabled but still in sites-available: one fact per host.
    enabled_by_host: dict[str, bool] = field(default_factory=dict)
    # Archived versions of this vhost, per host, newest first (the helper's archive listing).
    archives_by_host: dict[str, list[dict]] = field(default_factory=dict)
    error_log_by_host: dict[str, str] = field(default_factory=dict)
    error_tail_by_host: dict[str, list[str]] = field(default_factory=dict)
    missing_hosts: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    # Other files whose port-80 block still answers this (disabled) site's names.
    port80_elsewhere: list[str] = field(default_factory=list)
    # A managed file with no TLS at all (created proxy-only; certbot is the next step).
    http_only: bool = False

    @property
    def enabled(self) -> bool:
        """True unless the site is disabled on every host that reported it."""
        return any(self.enabled_by_host.values()) if self.enabled_by_host else True

    @property
    def disabled(self) -> bool:
        return bool(self.enabled_by_host) and not self.enabled

    def enabled_on(self, host: str) -> bool:
        return self.enabled_by_host.get(host, True)

    @property
    def disabled_on(self) -> list[str]:
        return [host for host in self.hosts if not self.enabled_on(host)]

    @property
    def drift_hosts(self) -> list[str]:
        """Hosts whose copy of this file differs from the first host's — [] when they agree.

        The two hosts are meant to serve the same file. A one-host restore, a hand edit or a run
        that stopped half-way can leave them apart, and the cards (built from the first host)
        would not show it (VERIFY A2).
        """
        reported = [host for host in self.hosts if host in self.raw_by_host]
        if len(reported) < 2:
            return []
        first = reported[0]
        reference = (self.raw_by_host[first], self.size_by_host.get(first))
        differ = [host for host in reported[1:]
                  if (self.raw_by_host[host], self.size_by_host.get(host)) != reference]
        return [first] + differ if differ else []

    @property
    def versions(self) -> list[dict]:
        """Archived versions grouped by content, newest first, with the hosts that hold each.

        A version is restorable only when every host the site is on has an identical copy: the
        restore is then one chain across all of them, and no host is left behind.
        """
        groups: dict[str, dict] = {}
        for host in self.hosts:
            for row in self.archives_by_host.get(host, []):
                sha = row.get("sha256") or ""
                key = sha or "%s:%s" % (host, row.get("path"))
                group = groups.setdefault(key, {
                    "sha256": sha, "file": row.get("file"), "size": row.get("size"),
                    "mtime": row.get("mtime") or "", "hosts": []})
                if host not in group["hosts"]:
                    group["hosts"].append(host)
                if (row.get("mtime") or "") > group["mtime"]:
                    group["mtime"] = row.get("mtime") or ""
        versions = []
        for group in groups.values():
            group["missing"] = [host for host in self.hosts if host not in group["hosts"]]
            group["restorable"] = bool(group["sha256"]) and not group["missing"]
            versions.append(group)
        return sorted(versions, key=lambda item: item["mtime"], reverse=True)

    @property
    def domains(self) -> list[str]:
        return self.names

    @property
    def https_names(self) -> list[str]:
        out: list[str] = []
        for host in self.hosts:
            for block in self.blocks.get(host, []):
                if block.is_https:
                    out.extend(n for n in block.names if n not in out)
        return out

    @property
    def on_both_hosts(self) -> bool:
        return len(self.hosts) > 1

    def block_count(self, host: str) -> int:
        return len(self.blocks.get(host, []))

    def file_text(self, host: str) -> str:
        return self.raw_by_host.get(host, "")


@dataclass
class DomainRow:
    domain: str
    host: str
    site_key: str
    site_label: str
    listen: str
    in_cert: bool
    cert_name: str | None
    days_left: int | None
    managed: bool
    file: str
    block: str = ""
    covered_by: str | None = None
    block_names: list[str] = field(default_factory=list)


def is_domain_name(name: str) -> bool:
    """Whether a server_name is a name a person manages.

    `_` (the catch-all), `localhost` and bare IPs are not domains: nothing can be issued for them,
    and the console used to show them as rows with an "Issue certificate" form (REVIEW §6).
    A wildcard *is* shown — it is a real `server_name`, and a certificate can cover it — it is the
    issue action that refuses it (VERIFY B: it used to vanish from every table).
    """
    if not name or name in ("_", "localhost") or name == "*":
        return False
    bare = name[2:] if name.startswith("*.") else name
    try:
        ipaddress.ip_address(bare)
        return False
    except ValueError:
        return True


def covered_by_sans(sans: list[str], name: str) -> bool:
    """The helper's `covers()` rule: an exact SAN, or `*.a.com` for exactly one extra label."""
    for san in sans:
        if san == name:
            return True
        if san.startswith("*.") and name.count(".") == san.count(".") and name.endswith(san[1:]):
            return True
    return False


@dataclass
class Model:
    sites: list[SiteView]
    domains: list[DomainRow]
    certs: dict[str, list[dict]]          # host -> certs
    cards: list[dict]                     # host health cards
    counts: dict[str, int]
    alerts: list[str]

    def site(self, key: str) -> SiteView | None:
        for site in self.sites:
            if site.key == key:
                return site
        return None

    def search(self, query: str) -> dict:
        q = (query or "").strip().lower()
        if not q:
            return {"sites": [], "domains": [], "certs": []}
        sites = [site for site in self.sites
                 if q in site.key.lower() or q in site.label.lower() or q in site.file.lower()]
        domains = [row for row in self.domains if q in row.domain.lower()]
        certs = [(host, cert) for host, rows in self.certs.items() for cert in rows
                 if q in cert["name"].lower() or any(q in n.lower() for n in cert.get("names", []))]
        return {"sites": sites, "domains": domains, "certs": certs}

    def nav_sites(self) -> list[dict]:
        return [{"key": site.key, "label": site.label, "hosts": site.hosts,
                 "managed": site.managed, "domains": len(site.names)} for site in self.sites]


def _site_key(file: str) -> str:
    """A site is its file: `planckly` is the site `planckly`, not one of its server_names.

    The file name is the only name that exists on disk, so it is the only one that can be
    the identity — every server_name in it is a *domain of* the site, not the site.
    """
    return file


def build(snapshots: dict[str, dict], config: Config, cards: list[dict],
          alerts: list[str]) -> Model:
    sites: dict[str, SiteView] = {}
    certs: dict[str, list[dict]] = {}
    reporting = [host for host in config.hosts if snapshots.get(host)]

    for host in config.hosts:
        snap = snapshots.get(host)
        if not snap:
            continue
        data = snap["data"] or {}
        certs[host] = data.get("certs", [])
        shared_file = data.get("shared_file") or {}
        for row in data.get("sites", []):
            info = row.get("managed_info") or None
            key = _site_key(row["file"])
            site = sites.get(key)
            if site is None:
                site = SiteView(key=key, label=key, file=row["file"],
                                managed=bool(row.get("managed")))
                sites[key] = site
            site.managed = site.managed or bool(row.get("managed"))
            if host not in site.hosts:
                site.hosts.append(host)
            if row.get("raw") is not None:
                site.raw_by_host[host] = row["raw"]
                site.size_by_host[host] = int(row.get("raw_bytes") or 0)
                site.truncated_by_host[host] = bool(row.get("raw_truncated"))
            site.enabled_by_host[host] = bool(row.get("enabled", True))
            site.archives_by_host[host] = list(row.get("archives") or [])
            site.error_log_by_host[host] = row.get("error_log") or ""
            site.error_tail_by_host[host] = list(row.get("error_tail") or [])
            site.blocks[host] = [
                Block(host=host, listen=" ".join(server.get("listen") or []) or "?",
                      names=list(server.get("names") or []),
                      proxy_pass=server.get("proxy_pass"),
                      cert=server.get("ssl_certificate"),
                      cert_exists=bool(server.get("cert_path_exists")),
                      locations=int(server.get("locations") or 0),
                      routes=list(server.get("location_list") or []),
                      max_body=server.get("max_body"))
                for server in row.get("servers", [])
            ]
            for item in row.get("shared") or []:
                if item not in site.shared:
                    site.shared.append(item)
            site.shared_by_host[host] = list(row.get("shared") or [])
            if shared_file:
                site.shared_files[host] = shared_file
            if info:
                site.upstream = ("%s:%s" % (info.get("upstream_host"), info.get("upstream_port"))
                                 if info.get("upstream_port") else site.upstream)
                site.max_body = info.get("max_body") or site.max_body
                site.cert_name = info.get("cert_name") or site.cert_name
                site.cert_owned = bool(info.get("cert_owned"))
                site.missing_in_cert = list(info.get("missing_in_cert") or [])
                if info.get("blocks"):
                    by_name = {b["block"]: b for b in site.managed_blocks}
                    for block in info["blocks"]:
                        if block.get("has_cert") is False and not block.get("upstream_port"):
                            continue  # a port-80 redirect, not a block card
                        known = by_name.get(block["block"])
                        if known is None:
                            block["seen_on"] = [host]
                            block["unreachable_on"] = (
                                [] if block.get("reachable", True) else [host])
                            site.managed_blocks.append(block)
                            by_name[block["block"]] = block
                        else:
                            known.setdefault("seen_on", []).append(host)
                            if block.get("reachable") is False:
                                bad = known.setdefault("unreachable_on", [])
                                if host not in bad:
                                    bad.append(host)
                elif not site.managed_blocks:
                    site.managed_blocks = [{
                        "block": info.get("site") or key,
                        "names": list(info.get("names") or []),
                        "upstream_host": info.get("upstream_host"),
                        "upstream_port": info.get("upstream_port"),
                        "max_body": info.get("max_body"),
                        "cert_name": info.get("cert_name"),
                        "cert_owned": bool(info.get("cert_owned")),
                        "missing_in_cert": list(info.get("missing_in_cert") or []),
                    }]
            if not site.managed_blocks:
                # A hand-written file still has blocks, and they are exactly what "move this block
                # into its own file" needs. `block_list` comes from the helper for every site; the
                # managed path above is the richer one when the file has the header.
                for item in row.get("block_list") or []:
                    if item.get("has_cert") is False and not item.get("upstream_port"):
                        continue  # a port-80 redirect, not a block card
                    known = next((b for b in site.managed_blocks
                                  if b["block"] == item["block"]), None)
                    if known is None:
                        site.managed_blocks.append({
                            "block": item["block"], "names": list(item["names"]),
                            "upstream_host": item.get("upstream_host"),
                            "upstream_port": item.get("upstream_port"),
                            "max_body": item.get("max_body"),
                            "cert_name": item.get("cert_name"),
                            "cert_owned": item.get("cert_name") == item["block"],
                            "missing_in_cert": [], "has_cert": bool(item.get("has_cert")),
                            "custom": list(item.get("custom") or []),
                            "shared_uses": list(item.get("shared_uses") or []),
                            "routes": list(item.get("routes") or []),
                            "seen_on": [host], "hand_written": not site.managed,
                            "unreachable_on": ([] if item.get("reachable", True) else [host]),
                        })
                    elif host not in known.get("seen_on", []):
                        known.setdefault("seen_on", []).append(host)


    # names, upstream and certificate for files the bash tool wrote (no header)
    for site in sites.values():
        seen: list[str] = []
        for host in site.hosts:
            for block in site.blocks.get(host, []):
                for name in block.names:
                    if name not in seen:
                        seen.append(name)
        site.names = seen
        # `_`, `localhost` and IPs are server_names, not domains: the overview card should not
        # show a catch-all as a chip (VERIFY B).
        site.domain_names = [name for name in seen if is_domain_name(name)]
        if not site.upstream or not site.cert_name:
            for host in site.hosts:
                for block in site.blocks.get(host, []):
                    if block.proxy_pass and not site.upstream:
                        site.upstream = block.proxy_pass.replace("http://", "")
                    if block.cert and not site.cert_name:
                        parts = block.cert.replace("\\", "/").split("/")
                        if "live" in parts and parts.index("live") + 1 < len(parts):
                            site.cert_name = parts[parts.index("live") + 1]
        site.legacy_suffix = site.file.endswith(".conf")
        site.rename_to = site.file[:-5] if site.legacy_suffix else site.file
        # Only hosts that are actually reporting count: a host with no snapshot makes every
        # site look "one host only", which would bury the real findings under noise. The host
        # table is where a silent host shows up.
        site.missing_hosts = [host for host in reporting if host not in site.hosts]
        site.flags = _site_flags(site)
    # A block with no `ssl_certificate` (certbot's `listen 80` redirect) must not claim the site's
    # certificate: `cert_name` falls back to the block name for identification, which is not the
    # same as the block using it. This runs after every block list is built, or the hand-written
    # pass below would put the fallback back.
    for site in sites.values():
        for block in site.managed_blocks:
            if block.get("has_cert") is False:
                block["cert_name"] = ""
                block["cert_owned"] = False
                block["missing_in_cert"] = []
    # hand-written files get the same cards, from their own server blocks; the console
    # shows them read-only because the helper will not edit a file it did not write
    for site in sites.values():
        if site.managed_blocks:
            continue
        for host in site.hosts:
            for block in site.blocks.get(host, []):
                if not block.names or not block.is_https:
                    continue
                site.managed_blocks.append({
                    "block": block.names[0], "names": list(block.names),
                    "upstream_host": (block.proxy_pass or "").replace("http://", "").rsplit(":", 1)[0]
                    or "—",
                    "upstream_port": (block.proxy_pass or "").rsplit(":", 1)[-1] or None,
                    "max_body": block.max_body,
                    "cert_name": block.cert_name, "cert_owned": False,
                    "missing_in_cert": [], "uncovered": [], "routes": block.routes,
                    "seen_on": [host], "read_only": True,
                })

    # Now that both lists exist, mark every site's blocks: `shared_with` is cluster-wide, because
    # a block extracted with --keep-cert can still share a lineage with the file it came from.
    every_site = list(sites.values())
    for site in every_site:
        _mark_shared_coverage(site, certs)
        _mark_blocks(site, certs, every_site)
        site.cert_labels = _cert_labels(site)
        site.http_only = bool(site.managed_blocks) and not any(
            block.get("has_cert") for block in site.managed_blocks)

    # Which block would the lift unblock: a block that uses one of its file's http-level directives
    # cannot move into a file of its own until that directive is loaded from somewhere else. The
    # same block on another host may already be unblocked, so the union of the file's copies decides
    # — if any host still defines the directive in the site file, the move would fail there.
    for site in sites.values():
        local = {"%s %s" % (item.get("kind"), item.get("name")) for item in site.shared}
        usage: dict[str, list[str]] = {}
        for block in site.managed_blocks:
            uses = [str(item) for item in (block.get("shared_uses") or [])]
            block["shared_uses"] = uses
            for item in uses:
                usage.setdefault(item, []).append(block["block"])
            block["lift_needed"] = [item for item in uses if item in local]
        site.shared_used_by = usage

    ordered = sorted(sites.values(), key=lambda s: (not s.managed, s.label))
    # names with no lineage covering them on any host the block lives on
    for site in ordered:
        for block in site.managed_blocks:
            block["uncovered"] = [
                name for name in (block.get("names") or [])
                if all(_covering_lineage(certs.get(host, []), name) is None
                       for host in (site.hosts or []))]

    for site in ordered:
        drift = site.drift_hosts
        if drift:
            alerts.append("%s differs between %s" % (site.label, " and ".join(drift)))
        if site.disabled:
            # Disabling removes this file's sites-enabled entry, but a port-80 redirect for the
            # same names can live in another file (chat2's is in `planckly`). Say where, rather
            # than let the site look fully off (VERIFY B).
            names = set(site.names)
            elsewhere: list[str] = []
            for other in ordered:
                if other is site:
                    continue
                for block in other.managed_blocks:
                    if block.get("has_cert") is False and names & set(block.get("names") or []):
                        elsewhere.append(other.file)
                        break
            site.port80_elsewhere = sorted(set(elsewhere))

    domains = _domains(ordered, certs)
    counts = {
        "sites": len(ordered),
        "managed": sum(1 for s in ordered if s.managed),
        "domains": len({row.domain for row in domains}),
        "certs": sum(len(rows) for rows in certs.values()),
        "expiring": sum(1 for rows in certs.values() for c in rows
                        if isinstance(c.get("days_left"), int) and 0 <= c["days_left"] < 30),
        "expired": sum(1 for rows in certs.values() for c in rows
                       if isinstance(c.get("days_left"), int) and c["days_left"] < 0),
        "orphans": sum(1 for rows in certs.values() for c in rows if not c.get("used_by")),
    }
    return Model(sites=ordered, domains=domains, certs=certs, cards=cards, counts=counts,
                 alerts=alerts)


def _site_flags(site: SiteView) -> list[str]:
    """Warnings only. The hand-written/managed kind is a tag in the template, not a flag.

    It used to be both, so a hand-written site showed a grey `hand-written` tag and an amber
    `hand-written` flag next to it — the same word twice, in two colours, meaning nothing
    different.
    """
    flags = []
    if site.missing_hosts:
        flags.append("only on %s" % ", ".join(site.hosts) if site.hosts else "on no host")

    for host in site.hosts:
        for block in site.blocks.get(host, []):
            if block.cert and not block.cert_exists:
                flags.append("cert file missing")
                break
    return flags


def _covering_lineage(certs: list[dict], name: str) -> str | None:
    """The lineage whose SANs cover this name, if any — not just the block's own cert.

    Wildcard-aware, with the same rule as the helper, so the page and the tool cannot disagree
    about whether `*.a.com` covers `x.a.com` (VERIFY B).
    """
    for cert in certs:
        if covered_by_sans(cert.get("names") or [], name):
            return str(cert.get("name") or "")
    return None


def _block_names(site: SiteView, name: str) -> list[str]:
    """Every name that would end up on one certificate if this name is issued for."""
    for block in site.managed_blocks:
        if name in (block.get("names") or []):
            return list(block.get("names") or [])
    return [name]


def _block_of(site: SiteView, name: str) -> str:
    """The managed block a name belongs to, for the domains table."""
    for block in site.managed_blocks:
        if name in (block.get("names") or []):
            return str(block.get("block") or "")
    return ""


def _domains(sites: list[SiteView], certs: dict[str, list[dict]]) -> list[DomainRow]:
    rows: list[DomainRow] = []
    seen: set[tuple[str, str]] = set()
    for site in sites:
        for host in site.hosts:
            days: int | None = None
            for cert in certs.get(host, []):
                if site.cert_name and cert["name"] == site.cert_name:
                    days = cert.get("days_left")
            # an https block wins over the redirect block that mentions the same name
            for block in sorted(site.blocks.get(host, []), key=lambda b: 0 if b.is_https else 1):
                for name in block.names:
                    if not is_domain_name(name):
                        continue
                    key = (name, host)
                    if key in seen:
                        continue
                    seen.add(key)
                    covered_by = _covering_lineage(certs.get(host, []), name)
                    rows.append(DomainRow(
                        domain=name, host=host, site_key=site.key, site_label=site.label,
                        listen=block.listen, block=_block_of(site, name),
                        in_cert=covered_by is not None, cert_name=site.cert_name,
                        days_left=days, managed=site.managed, file=site.file,
                        covered_by=covered_by,
                        block_names=_block_names(site, name)))
    return sorted(rows, key=lambda r: (r.domain, r.host))

async def nav(app) -> tuple[list[dict], dict]:
    """The sidebar only: site keys, which hosts have them, and the count it shows.

    The middleware used to run the whole `load` here, for every authenticated request — including
    POSTs and the SSE poll — and that builds every site from every snapshot's raw file.
    """
    from . import inventory

    config: Config = app.state.config
    snapshots = await inventory.load_snapshots(app)
    sites: dict[str, dict] = {}
    for host in config.hosts:
        snap = snapshots.get(host)
        if not snap:
            continue
        for row in ((snap.get("data") or {}).get("sites") or []):
            key = row.get("file") or ""
            if not key:
                continue
            entry = sites.setdefault(key, {"key": key, "label": key, "hosts": [],
                                           "managed": False})
            if host not in entry["hosts"]:
                entry["hosts"].append(host)
            entry["managed"] = entry["managed"] or bool(row.get("managed"))
    ordered = sorted(sites.values(), key=lambda item: (not item["managed"], item["label"]))
    return ordered, {"sites": len(ordered),
                     "managed": sum(1 for item in ordered if item["managed"])}


async def load(app) -> "Model":
    """The single entry point: snapshots -> sites, domains, counts, alerts."""
    from . import inventory, jobs

    config = app.state.config
    snapshots = await inventory.load_snapshots(app)
    queue = await jobs.queue_by_host(app.state.pool)
    cards = inventory.host_cards(snapshots, config, queue)
    alerts = []
    for card in cards:
        if not card.get("seen"):
            alerts.append("%s has never published an inventory" % card["host"])
            continue
        if card.get("stale"):
            alerts.append("%s last published %d seconds ago" % (card["host"], card["age_s"]))
        if card.get("drift"):
            alerts.append("%s has a different config.json" % card["host"])
        if card.get("queued") and not card.get("stale"):
            alerts.append("%s has %d queued job(s)" % (card["host"], card["queued"]))
    return build(snapshots, config, cards, alerts)

def _cert_labels(site: SiteView) -> list[str]:
    """Every lineage the site's blocks own, in block order — the overview showed only the first."""
    labels: list[str] = []
    for block in site.managed_blocks:
        name = block.get("cert_name") or ""
        if name and name not in labels:
            labels.append(name)
    return labels


def _mark_shared_coverage(site: SiteView, certs: dict[str, list[dict]]) -> None:
    """Flag names another certificate also lists — harmless, but worth seeing.

    Extracting a block gives it its own certificate and leaves the old lineage alone: its SANs still
    cover the moved names even though nothing serves them from it any more. Nothing breaks (two
    valid certificates may cover one name), so this only marks it on the block, with the certificate
    named in a tooltip — no warning, no action.
    """
    for block in site.managed_blocks:
        names = block.get("names") or []
        own = block.get("cert_name") or ""
        others: list[str] = []
        for host in site.hosts:
            for cert in certs.get(host, []):
                if cert.get("name") == own or cert.get("name") in others:
                    continue
                if any(covered_by_sans(cert.get("names") or [], name) for name in names):
                    others.append(cert["name"])
        block["also_covered_by"] = others

def _missing_from_certs(block: dict, certs: dict[str, list[dict]], site: SiteView) -> list[str]:
    """Per-name coverage for a hand-written block, from the certificates each host reports.

    `block_list` (the hand-written payload) carries no `missing_in_cert`: the helper computes
    that only for a file it can re-render. Without this the cards claimed every hand-written
    block was complete, even one whose certificate misses its only name.
    """
    cert = block.get("cert_name") or ""
    missing: list[str] = []
    for name in block.get("names") or []:
        for host in (block.get("seen_on") or site.hosts):
            row = next((item for item in certs.get(host, []) if item.get("name") == cert), None)
            if row is None or not covered_by_sans(row.get("names") or [], name):
                missing.append(name)
                break
    return missing


def _mark_blocks(site: SiteView, certs: dict[str, list[dict]],
                 all_sites: list[SiteView] | None = None) -> None:
    """Per block: who else uses its certificate, and whether the block is complete.

    Three separate facts, because they mean different things to the operator:
    `shared_with` (another block uses the same lineage — harmless, but expanding it would re-issue
    for them too, so the console will not do that), `missing_in_cert` (names this block serves that
    the lineage does not), and `complete` (has a certificate that covers every name, present on
    every host the block lives on) — the card's green outline.

    Sharing is counted across **all** sites, not only this file: an extracted block can keep a
    lineage that the file it came from still uses (VERIFY A7 in the demo), and expanding it would
    change that other site too.
    """
    by_cert: dict[str, list[tuple[str, str]]] = {}
    for owner in (all_sites or [site]):
        for block in owner.managed_blocks:
            cert = block.get("cert_name") or ""
            if cert and block.get("has_cert"):
                by_cert.setdefault(cert, []).append((owner.key, block["block"]))
    for block in site.managed_blocks:
        # The same block name appears once per host, and once more for certbot's http redirect
        # block (same server_name), so `seen_on` arrived as api01, api01, api02, api02.
        block["seen_on"] = list(dict.fromkeys(block.get("seen_on") or []))
        if block.get("hand_written") and block.get("cert_name"):
            block["missing_in_cert"] = _missing_from_certs(block, certs, site)
        missing = list(block.get("missing_in_cert") or [])
        block["missing_in_cert"] = missing
        cert = block.get("cert_name") or ""
        others = sorted({
            name if owner_key == site.key else "%s in %s" % (name, owner_key)
            for owner_key, name in by_cert.get(cert, [])
            if (owner_key, name) != (site.key, block["block"])})
        block["shared_with"] = others
        # Whether the console may offer "Issue"/"Expand" here: the helper can only edit the
        # certificate lines of a block that has them. A shared lineage cannot be expanded, but a
        # block that keeps one can be given a lineage of its own (named after the block) — so the
        # button is offered unless the block's own lineage is the shared one (VERIFY A7).
        block["can_issue"] = (bool(cert) and bool(block.get("has_cert"))
                              and (not block["shared_with"] or cert != block["block"]))
        block["own_certificate"] = bool(cert) and bool(block["shared_with"]) \
            and cert != block["block"]
        exists = True
        if cert:
            for host in block.get("seen_on") or site.hosts:
                row = next((c for c in certs.get(host, []) if c.get("name") == cert), None)
                if row is None:
                    exists = False
        block["cert_present"] = exists
        # What the card marks per name: the ones this block's certificate does not cover. With no
        # certificate at all that is every name, which is the honest reading.
        block["not_covered"] = missing if cert else list(block.get("names") or [])
        block["complete"] = bool(cert) and not missing and exists
