"""What the helper is about to write, without running it.

The console shows the exact text a change will put on disk *before* anything is queued. That
text must not be a second implementation of the vhost template — a preview that renders
differently from the tool is worse than no preview. So the helper module is loaded and its own
`render_file` / `render_block` are called. They are pure functions of the arguments, which is
why this needs no subprocess, no root and no fake root.

The helper is a script, not an installed package, so it is imported by path from the command the
config already points at (`config.helper`, e.g. `/usr/local/sbin/nginx-add-proxy`) — the file the
console would execute. The result is cached per (path, mtime).
"""
from __future__ import annotations

import importlib.util
import os
import sys
from importlib.machinery import SourceFileLoader

from .config import Config
from .validate import ChangeRequest, split_command

_cache: dict[tuple[str, float], object] = {}

MODULE_NAME = "nginx_add_proxy_rendering"


def helper_path(config: Config) -> str:
    """The file `config.helper` would execute (it may be `"python" "helper.py"`)."""
    return split_command(config.helper)[-1]


def helper_module(config: Config):
    path = helper_path(config)
    stamp = os.path.getmtime(path)
    key = (path, stamp)
    module = _cache.get(key)
    if module is None:
        # An explicit loader, because the installed helper is `/usr/local/sbin/nginx-add-proxy` —
        # no `.py` suffix, which makes `spec_from_file_location` return None and this page fail.
        # (Found by the two-host rig: on a real host the review page of every change returned 500,
        # while the dev harness — whose helper *is* a .py file — never noticed.)
        loader = SourceFileLoader(MODULE_NAME, path)
        spec = importlib.util.spec_from_loader(MODULE_NAME, loader)
        if spec is None:
            raise RuntimeError("cannot load the helper from %s" % path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        loader.exec_module(module)
        _cache.clear()  # one entry is enough; a redeploy invalidates it by mtime
        _cache[key] = module
    return module


def _cert_paths(config: Config, cert_name: str) -> tuple[str, str]:
    """The same seam the helper uses, so a dev preview shows the fake root it will really write."""
    le_dir = os.environ.get("NAP_LE_DIR", "/etc/letsencrypt")
    live = os.path.join(le_dir, "live", cert_name)
    return os.path.join(live, "fullchain.pem"), os.path.join(live, "privkey.pem")


def _block_kwargs(config: Config, request: ChangeRequest) -> dict:
    cert_name = request.names[0]
    cert, key = _cert_paths(config, cert_name)
    return {"names": list(request.names), "upstream_host": str(request.upstream_host),
            "upstream_port": int(request.port or 0), "max_body": str(request.max_body),
            "cert": cert, "key": key, "cert_name": cert_name}


def preview_text(config: Config, request: ChangeRequest, current: str = "") -> dict:
    """The file this change produces, so the console can show a real diff.

    Returns {"kind": "file" | "block" | "none", "path": str | None, "text": str, "note": str}.
    `text` is the *whole* file after the change when `current` is known (the inventory's copy of it),
    which is what makes a git-style diff possible; without it, the fragment is returned instead.
    """
    module = helper_module(config)
    if request.action == "add":
        site = request.names[0]
        text = module.render_file(site=site, blocks=[_block_kwargs(config, request)])
        return {"kind": "file", "path": "/etc/nginx/sites-available/%s" % site, "text": text,
                "note": "A new managed file, with no suffix — the file name is the site's "
                        "identity. Nothing else on either host is touched."}
    if request.action == "add-block":
        block = module.render_block(**_block_kwargs(config, request))
        path = "/etc/nginx/sites-available/%s" % request.site
        text = (current.rstrip("\n") + "\n\n" + block) if current else block
        return {"kind": "block", "path": path, "text": text,
                "note": "Appended to the existing file; every block already in it keeps its "
                        "exact text."}
    if request.action == "add-names":
        path = "/etc/nginx/sites-available/%s" % request.site
        if not current:
            return {"kind": "none", "path": path, "text": "",
                    "note": "The existing block's server_name line gains the names above and the "
                            "block's certificate is expanded to cover them. No new block, no new "
                            "file."}
        # The same two functions the helper uses, so the preview cannot drift from what it writes:
        # the block body is parsed the way the tool parses it, then one line is edited.
        site = module.Site(path=path, enabled=True, raw=current)
        block = next((b for b in site.blocks_meta
                      if b["block"] == request.block or request.block in b["names"]), None)
        if block is None:
            return {"kind": "none", "path": path, "text": "",
                    "note": "That block is no longer in the file this host reported."}
        names = list(block["names"]) + [n for n in request.names if n not in block["names"]]
        body = site.raw[block["start"]:block["end"]]
        text = (site.raw[:block["start"]] + module.add_names_to_block_text(body, names)
                + site.raw[block["end"]:])
        text = module._update_names_header(text, block, names)
        return {"kind": "none", "path": path, "text": text,
                "note": "Only the server_name line moves (and the `# names:` line that describes "
                        "it): every location, header and comment in the block stays as it is."}
    if request.action == "remove-names":
        path = "/etc/nginx/sites-available/%s" % request.site
        if not current:
            return {"kind": "none", "path": path, "text": "",
                    "note": "The block's server_name line loses those names, and the port-80 "
                            "redirect block is rewritten for the rest. The certificate is left "
                            "alone: its SANs still list the removed names, which is harmless."}
        site = module.Site(path=path, enabled=True, raw=current)
        block = next((b for b in site.blocks_meta
                      if b["block"] == request.block or request.block in b["names"]), None)
        if block is None:
            return {"kind": "none", "path": path, "text": "",
                    "note": "That block is no longer in the file this host reported."}
        remaining = [name for name in block["names"] if name not in request.names]
        body = site.raw[block["start"]:block["end"]]
        text = site.raw[:block["start"]] + module.add_names_to_block_text(body, remaining) \
            + site.raw[block["end"]:]
        text = module._update_names_header(text, block, remaining)
        text = module._update_http_redirects(text, block["names"], remaining)
        return {"kind": "none", "path": path, "text": text,
                "note": "The server_name line (and its `# names:` comment) loses those names, and "
                        "the port-80 redirect is rewritten for the rest. Nothing else moves."}
    if request.action == "edit-block":
        path = "/etc/nginx/sites-available/%s" % request.site
        if not current:
            return {"kind": "none", "path": path, "text": "",
                    "note": "Only the block's proxy_pass and client_max_body_size lines move."}
        # The helper's own splice function, so the preview is the text it will write.
        site = module.Site(path=path, enabled=True, raw=current)
        block = next((b for b in site.blocks_meta
                      if b["block"] == request.block or request.block in b["names"]), None)
        if block is None:
            return {"kind": "none", "path": path, "text": "",
                    "note": "That block is no longer in the file this host reported."}
        body = site.raw[block["start"]:block["end"]]
        new_body = module.edit_block_text(
            body, host=str(request.upstream_host), port=int(request.port or 0),
            max_body=str(request.max_body), old_host=block["upstream_host"],
            old_port=int(block["upstream_port"] or 0))
        text = site.raw[:block["start"]] + new_body + site.raw[block["end"]:]
        text = module._update_header_line(text, block, "upstream",
                                          "%s:%s" % (request.upstream_host, request.port))
        text = module._update_header_line(text, block, "max-body", str(request.max_body))
        return {"kind": "none", "path": path, "text": text,
                "note": "Only the block's proxy_pass, its client_max_body_size line and the two "
                        "header comments that describe them move."}
    return {"kind": "none", "path": None, "text": "",
            "note": "Only this block's two ssl_certificate lines are repointed at the lineage that "
                    "will serve it (and the `# cert-name:` line if it changes). Every location, "
                    "header and comment in the block stays as it is."}
