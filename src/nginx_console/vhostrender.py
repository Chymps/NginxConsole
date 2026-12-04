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


def preview_text(config: Config, request: ChangeRequest) -> dict:
    """The text this change produces, and what kind of change it is.

    Returns {"kind": "file" | "block" | "none", "path": str | None, "text": str, "note": str}.
    `file` is a whole new vhost file (`add`), `block` is a block appended to an existing managed
    file (`add-block`), and `none` means the change touches no file at all (`issue-cert`).
    """
    module = helper_module(config)
    if request.action == "add":
        site = request.names[0]
        text = module.render_file(site=site, blocks=[_block_kwargs(config, request)])
        return {"kind": "file", "path": "/etc/nginx/sites-available/%s" % site, "text": text,
                "note": "A new managed file, with no suffix — the file name is the site's "
                        "identity. Nothing else on either host is touched."}
    if request.action == "add-block":
        text = module.render_block(**_block_kwargs(config, request))
        return {"kind": "block", "path": "/etc/nginx/sites-available/%s" % request.site,
                "text": text,
                "note": "Appended to the existing file; every block already in it keeps its "
                        "exact text."}
    if request.action == "add-names":
        return {"kind": "none", "path": "/etc/nginx/sites-available/%s" % request.site,
                "text": "",
                "note": "The existing block's server_name line gains the names above and the "
                        "block's certificate is expanded to cover them. No new block, no new "
                        "file; the preview will show the exact diff per host."}
    return {"kind": "none", "path": None, "text": "",
            "note": "No file changes: this only issues the certificate the block's names need."}
