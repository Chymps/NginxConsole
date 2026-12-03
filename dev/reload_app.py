"""The application object `uvicorn --reload` re-imports. Not used by the tests.

`dev/devserver.py` does the one-time setup — fake root, migrations, dev users, stub binary
environment — and then starts uvicorn against this module, watching `src/` only. Editing a
route, the viewmodel or the inventory restarts the process; editing a template, the CSS or
`app.js` does not, because those are read from disk on every request.

The Windows event-loop policy has to be set *here*: the reloaded child is a fresh process that
imports this module, never `main()`, and psycopg's async connections refuse the Proactor loop
that Windows picks by default. Setting it in `devserver.main()` alone fixes the parent and
leaves every reload broken.
"""
from __future__ import annotations

import asyncio
import os
import sys

if sys.platform == "win32":  # pragma: no cover - development on Windows only
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from nginx_console.app import create_app  # noqa: E402
from nginx_console.config import load  # noqa: E402

app = create_app(load(os.environ.get("NGINX_CONSOLE_CONFIG")))
