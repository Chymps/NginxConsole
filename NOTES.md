# NOTES — state, deviations and decisions

`DESIGN.md` is the specification. This file records where the implementation, the local setup or the
plan diverged from it and why, plus the constraints that have bitten before. It is deliberately
short: the chronological build log through 2026-12-05 lives, entry by entry, in
[`docs/history/build-log.md`](docs/history/build-log.md). Add new dated entries *there*; change this
file only when the present state, a deviation or a decision changes. Open defects and a suggested
order of work are in `REVIEW-2026-12-05.md` (repository files; the release bundle carries this one
alone).

## Status (2026-12-05)

- Phases 0–5 are implemented: helper, console, queue and change flow, users/audit, packaging and
  runbook.
- Phase 6 (the hosts) is **not started**. Nothing has been run against api01 or api02.
- Local: `dev/devserver.py` and `dev/smoke.py` green; `pytest -n auto` green (418 passed, 1 skipped
  without `E2E=1`, on 2026-12-05); `ruff check .` clean. The two-host rig is green as well:
  `dev/hosts/twins.py` passes on Ubuntu 22.04 / Python 3.10 from the real `deploy/bundle.sh` tarball,
  and `docker exec cat` on both hosts shows the name the walkthrough added.
- Phase 5 was exercised in a throwaway Ubuntu 22.04 container, not on a host. Covered by
  `tests/deploy/`: units, sudoers, `install.sh`, `bundle.sh`, the backup job, the admin wrapper and
  the README↔install path set. Still unproved on a real machine: a unit starting under systemd,
  `migrate` against the real Postgres, the helper's `sudo -n` path, and the service behind nginx.
  Those are phase 6's first four steps.
- The console can *add*, *restructure* and *manage* — site, server block, names (including removing
  them), certificate, lift, extract, edit an upstream, disable/enable a site, restore an archived
  vhost, see the certbot timer and recent error lines. §7 of the review is covered.

## How to run it locally

Prerequisites: Docker (for a throwaway Postgres) and the repo's `.venv`. The venv is created with the
runtime interpreter; no Python install is needed on the machine.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"

docker run -d --name nc-dev-pg -e POSTGRES_PASSWORD=ncdev -e POSTGRES_DB=nginx_console ^
    -p 55432:5432 postgres:17-alpine

.venv\Scripts\python.exe -u dev\devserver.py     # builds dev/fake-root, migrates, seeds users
```

Then open <http://127.0.0.1:9100> and sign in as `admin` / `dev-password-123` (`operator` has the
same password). The TOTP secret for both is `JBSWY3DPEHPK3PXP`; a code is needed for the first change
in each 20-minute window.

Run the server **detached and unbuffered**. As a child of the agent harness it dies at the first
reload:

```powershell
Start-Process .venv\Scripts\python.exe -ArgumentList '-u','dev\devserver.py' `
    -RedirectStandardOutput $env:TEMP\nginx-console-dev.log
```

`dev\smoke.py` walks the product over HTTP (login → preview → apply → add names → register → logout)
and is the acceptance check. It resets what a previous run created, so it can be run twice against one server:

```powershell
.venv\Scripts\python.exe dev\smoke.py
```

`dev\fake-root\` is rebuilt on every start (`NGINX_CONSOLE_KEEP_FAKE=1` keeps manual changes).
`dev\lastjobs.py` prints the latest jobs and their results — the fastest way to see what the helper
actually did. The two-host rig is `dev/hosts/` (`docker compose up -d --build`, then `twins.py`;
`dev/hosts/README.md` says what is real and what is stubbed).

pytest needs a writable temp dir on this box; point `TEMP` inside the workspace (`pytest-of-*/` is
gitignored):

```powershell
$env:TEMP = Join-Path $PWD 'pytest-of-asdfg'; .venv\Scripts\python.exe -m pytest -n auto
```

## Deviations from DESIGN.md

Development environment only:

1. **No htmx** (§6.1 lists a vendored bundle). The change page refreshes itself with
   `<meta http-equiv="refresh">` while a job is queued or running, and the job log uses
   `EventSource`; both are CSP-clean without a third party. Decided 2026-12-03: leave it out.
2. **`add-names` in the UI recovers less context.** Opened for a site that is in no snapshot (for
   example right after a restart) it answers 404 rather than guessing.
3. **Session cookie on the dev server.** `__Host-nc_session` requires `Secure`, which browsers honour
   only over https or localhost. The dev server runs on plain `http://127.0.0.1:9100`, so the cookie
   is `nc_session` without the flag. On the hosts `base_url` is https and the `__Host-` cookie is
   used exactly as specified.
4. **The helper is invoked through an interpreter in development.** `config.helper` may carry
   arguments (`"<python>" "<script>"`), split like a shell would, because a shebang script cannot be
   executed directly on Windows. On the hosts it is the single path
   `/usr/local/sbin/nginx-add-proxy`.
5. **`helper.run` uses threads, not `asyncio.create_subprocess_exec`.** The dev box runs the Selector
   event loop (psycopg needs it on Windows) and that loop cannot start subprocesses there. Behaviour
   on the hosts is the same: stream stderr line by line, parse stdout, SIGTERM on timeout.
6. **Windowless certificate decision in `add`.** The helper prefers an existing lineage whose SANs
   cover *every* name (`reuse`), then refuses a lineage named after the primary that does not cover
   them (`lineage_conflict`). That is §5.5 as written; noted because the bash tool reused per single
   name and would happily point at a certificate covering only one of them.

Packaging (also recorded in DESIGN.md §4/§8):

7. **Thirteen sudoers verbs.** `deploy/sudoers` allows `add`, `add-block`, `add-names`,
   `remove-names`, `issue-cert`, `edit-block`, `extract-block`, `lift-shared`, `register`, `disable`,
   `enable`, `restore` and
   `inventory --json`. `tests/deploy/test_sudoers.py` replays the argv `helper_argv()` produces for
   every action (plus the read path) and asserts the pattern set is *exactly* those thirteen, so the
   file cannot drift from the code and the console cannot grow a verb the host will refuse.
   `prepare`, `remove`, `list`, a bare `test` and `archives` stay off the list: the first four live
   on the human CLI, and the console reads archive listings from `inventory --json`.
8. **`backup.py`, not `backup.sh`.** The "exactly three members, 0600, replace-not-duplicate, 31 days
   out / 29 days kept" contract is worth executing, and bash cannot be tested on this dev box.
9. **`nginx-rename-site` ships too**, next to the helper, but is *not* in sudoers: it is a host CLI
   and never reachable from the console.
10. **The vhost snippet drops the websocket upgrade headers.** The console's only stream is SSE, which
    needs no `Upgrade`; referencing `$connection_upgrade` would keep the vhost dependent on the map
    declared inside the `planckly` site file.
11. **`requirements.lock` is generated, not compiled.** `make-lock.sh` downloads target-platform
    wheels (cp310, manylinux2014_x86_64) and hashes what it got: 26 packages, no `pip-compile`. The
    bundle is 38 MB unpacked against an 80 MB budget.

## Things the specification got wrong (fixed in DESIGN.md, recorded here)

- §5.3 said a site has an HTTP→HTTPS block **and** an HTTPS block. The bash template renders one
  HTTPS block only; the port is byte-compatible with it (`tests/helper/golden/legacy-single.conf` is
  generated from the real bash function, and `test_parity.py` compares against it).
- `tests/vectors/names.json` initially treated `app.planckly` as invalid. By the helper's generic
  rules it is a valid two-label name; the suffix policy is console-side, as §5.4 now says.
- The renewal file and the vhost share a basename, so an `add-names` backup needs a distinct name
  inside the archive directory (`renewal.conf`).

## Decisions worth not re-litigating

- **React was declined (2026-12-03).** The console's facts — which certificate covers which name,
  which block owns a lineage — are computed in `viewmodel.py` and formatted server-side, so a SPA
  would need a JSON API duplicating that surface; the CSP is `default-src 'self'` with no inline
  script; `?rename=` renders its dialog server-side so the link works with JS off; and `smoke.py`
  asserts the real HTML a browser gets. `DESIGN.md` §2 keeps React in the *replaced* column.
- **The front end is plain scripts, split by widget** — one file per widget under `static/js/`
  (switcher, joblog, dialogs, domains, preview, copy, otp, shares), no build step. Each file is a
  self-contained IIFE that calls its own init and may return early; no `import`/`export`/`require`,
  so `cat` still merges them into one working script; each file stays under 120 lines. All three
  rules are asserted, and each script is included exactly once per page.
- **The helper is the only writer to nginx.** The console queues jobs and never edits a vhost itself.
  Destructive operations — removing a name, deleting a block, a site or a certificate — stay on the
  CLI.
- **New files carry no `.conf`** (`sites-available/<primary>`), matching `planckly` and Debian
  practice. Discovery accepts either name and existing `.conf` files are left alone.
- **`register` is the privileged verb, not `prepare`.** `prepare` execs the whole legacy bash script;
  `register` is one narrow, validated, JSON-answering call that touches only `registrations.json`.
  One registration serves the cluster, stored sealed with the app key, and the password travels on
  stdin — never in argv, never in a job row.
- **Edits are minimal splices.** `add-names` rewrites the `server_name` line (and the `# names:`
  comment beside it) and nothing else, so a bespoke block keeps its locations, `if`s and headers.
  Re-rendering from the simple-proxy template is a bug, not a shortcut.
- **http-level directives move once** with `lift-shared` into `conf.d/nginx-console-shared.conf`;
  after that a block that used them can be extracted, and the verb answers `nothing_to_lift`.
- **Phase 6 is host-only and step-by-step**, each step with approval.

## The working loop

Per edit, run the smallest target that can fail. Full suite + `ruff` + smoke once at the end of a
batch, before the commit. `dev\check_fast.py` is ruff plus `tests/app` and `tests/helper` with
`-x`, which is the whole per-change loop in one command.

| if the change touches | run |
|---|---|
| a route, `viewmodel.py`, a template, CSS or `static/js/` | `pytest tests/app` and `node tests/app/app_js.test.mjs` |
| `script/nginx_add_proxy.py` | `pytest -q -n auto tests/helper` |
| `script/acme_dns_hook.py` (the auth hook `install.sh` installs) | `pytest tests/deploy/test_acme_dns_hook.py` |
| `deploy/` | `pytest tests/deploy` |
| anything user-visible, before a commit | `dev/smoke.py` |
| anything that reaches a host | `dev/hosts/twins.py`, and `E2E=1 pytest tests/e2e` |

Costs on this box (16 cores): the browser harness 0.1 s; `tests/app` ~1 s and `tests/deploy` ~2 s;
`tests/helper` ~10.5 s and the whole suite ~11 s under `-n auto` (`pytest-xdist` is pinned in
`requirements-dev.txt`). The waiting is smoke (~90 s, it polls and sleeps on purpose) and `twins.py`
(~2.5 min, mostly a TOTP window and a retry loop) — not the code.

Two things about the dev server that mislead: it is started only for its one-time setup (fake root,
migrations, users), and its reloader watches `src/` only — it can miss an edit, so restart it before
a smoke run rather than trusting the reload. `--no-reload` gives a server that stays put.

## Constraints that have bitten before

Each was a real defect, found by the two-host rig, the browser walkthrough or a live review. The
named tests keep them fixed; the detail is in the build log.

- **The installed helper has no `.py` suffix.** `vhostrender` must load it through an explicit
  `SourceFileLoader`: `spec_from_file_location` returns `None` for `/usr/local/sbin/nginx-add-proxy`,
  which took the review page of *every* change down in production. A test loads a helper copied to a
  suffix-less path.
- **Never derive `<name>.conf`.** `include sites-enabled/*` loads suffix-less files; `sites()` records
  the `sites-available` path, `enable()` uses the file's own name, and `apply_file()` writes the path
  it was given.
- **Only a block with a real `ssl_certificate` owns a certificate.** certbot's `listen 80` redirect
  block shares a `server_name` but has no certificate; counting it produced a phantom "shared
  lineage" that refused every `add-names` on the production file.
- **`# site:` names a block only when it is one of that block's names**, otherwise the file name leaks
  in as a block key and the console offers an invalid domain.
- **Dry runs must run `require_prereqs` first.** They used to return before it, so "the dry run
  passed" only meant "nothing exists yet", and a chained run started a certificate call it already
  knew would fail.
- **`source_group` is the preview a run belongs to**, not the group: `(source_group, host)` is unique,
  so a re-check can enqueue into the group the page is showing. Re-check and register must
  de-duplicate the host list, or the two jobs per host collide on that index.
- **A step's Done must not sit beside its own action.** When a DNS step already offers Register, a
  second Done only re-runs the failing check.
- **The dev `dig` stub answers from `cname.json` first, then `registrations.json`.** Without the
  fallback a name registered through the UI can never pass its own check, so Done sticks on
  `no DNS entry found`; an explicit wrong record must stay testable.
- **Playwright installs into `.playwright/` and needs `TEMP` inside the workspace.** The E2E test sets
  both up itself and is skipped unless `E2E=1`. It cannot reach the Docker API (a named pipe refused
  to child processes), so it verifies through the consoles — which is the point of a browser test.
- **TOTP codes are single-use per 30-second window**; the smoke waits for a fresh one before a
  step-up.

## The console, in one screen

- **Overview** (`/`): the host table (roster from `config.json` against the last inventory each host
  published, with queue counts), the site grid, and the all-domains table — filtered in the browser,
  sorted by soonest expiry, with a server-side `?domain=` fallback.
- **Site page** (`/sites/<file>`): block cards (each name with a covered / open-lock glyph,
  certificate, routes, `custom config` and `needs lift` flags, green outline when complete), the
  *Domains needing attention* table, the *Shared directives* panel, and *File contents* — the raw
  vhost per host.
- **Change flow**: review (a git-style diff of the exact text the helper will write) → **Begin
  Process** with a TOTP code → one chained group per host, dry run then real run → a per-host
  timeline whose DNS step registers inline and re-checks with **Done** → a finished change lands on
  the site.
- **Restructure**: *Add server block*, *Add names*, *Issue certificate*, *Extract block*, *Lift
  directives* — all through the same review → begin → chain.
- **Auth**: password login with lockout, invite-only accounts, a 20-minute TOTP step-up window, a
  replay guard, and an admin CLI for reset / enable / disable. Every action is audited.
- **Without JS**: `?rename=`, `?add=`, `?issue=`, `?addblock=`, `?help=hosts`, `?cli=blocks` and
  `?begin=1` open their dialog server-side, and every filter is a real GET.

## Next, in order

1. **Phase 6, host by host, with approval per step**: `nginxadmin` and `/etc/nginx-console`, the
   helper beside the legacy script on api01, `migrate` against the real database, then api02 and the
   service behind nginx.
2. **The review's defects first.** `REVIEW-2026-12-05.md` §9 orders them: `issue-cert` destroying
   custom blocks and expanding shared certificates; the job stream, cancel and register 500s; `Origin`
   on every POST; then the helper's SIGTERM/rollback and the atomic chain insert.
3. **The remaining day-to-day feature**: remove a name from a site. Disable/enable, restore,
   renewal visibility and recent error lines are in place (2026-12-05).

## Build-log index

Every entry, in order; full text in [`docs/history/build-log.md`](docs/history/build-log.md). The old
text is also reachable from this file's own history: `git log -p NOTES.md`.

| date | entry | what it settled |
|---|---|---|
| 12-03 | UI rework | site-centric model: site → block → domain; switcher, search |
| 12-03 | Navigation and the add-names dialog | breadcrumbs; `<dialog>` with a no-JS `?add=1` |
| 12-03 | Multi-block sites | per-block headers and certificates; `add-block` |
| 12-03 | Fixed after the live review | splicing block 0 no longer deletes the file header |
| 12-03 | The site page shows the file itself | *File contents*, raw text capped at 64 KB |
| 12-03 | The `.conf` suffix is a convention | suffix-agnostic discovery; never derive `.conf` paths |
| 12-03 | Domains table shows the certificate, and can issue one | `issue-cert`; the SSL column |
| 12-03 | Site page: block cards, routes, Configuration last | `location_list`; one card per block |
| 12-03 | One page instead of two listings | `/sites` and `/domains` folded into `/` |
| 12-03 | A site is its file; block cards everywhere | identity = basename; hand-written cards |
| 12-03 | Renaming the `.conf` suffix away | host CLI `nginx-rename-site`; dialog only |
| 12-03 | Dialogs that would not close | one IIFE per widget; `open` promoted to a modal |
| 12-03 | React was considered and declined | stays Jinja + plain JS |
| 12-03 | Packaging: the `deploy/` tree | units, sudoers replay, bundle/install proved in a container |
| 12-03 | Overview: hosts as a table | seven columns; `queue_by_host`; one `button` base rule |
| 12-03 | Working loop | per-change targets; `pytest-xdist`; dev server reload |
| 12-03 | Overview: every domain, filtered in the browser | cap removed; expiry order; client-side filter |
| 12-03 | `app.js` is now four modules | IIFE per widget; `cat`-reversible; under 120 lines each |
| 12-03 | Confirm before queueing, and a preview timeline | render → confirm → queue; six steps |
| 12-03 | Labels explain themselves | `_labels.html`; honest hand-written add-block dialog |
| 12-03 | Registering a name is a button now | `register` verb; one narrow privilege |
| 12-03 | The change page is a run you start | phase sentence; `Begin Process`; apply-group bug |
| 12-03 | One click: the dry run, then the real run | chained group; dry runs now check prerequisites |
| 12-03 | The code gate on Begin Process | `otp.js` disables submit until six digits |
| 12-03 | The code field ate pasted codes | counts digits; a pasted secret is explained |
| 12-03 | The DNS step, in one place, in the right order | Register xor Done; inline register; Copy |
| 12-03 | One registration for the cluster | sealed row, adopt job, payload on stdin |
| 12-03 | The running step stays open | state-based step selection; spinner |
| 12-03 | A real certificate without touching production | `NAP_CERTBOT_SERVER`; three testing levels |
| 12-03 | Dev DNS follows the registration | `dig` stub fallback, so Done gets through |
| 12-04 | One page, one group | re-check stays in the group; `source_group` = preview |
| 12-04 | A two-host rig, and the four bugs it found | suffix-less loader, block naming, cert owner, adopt sentence |
| 12-04 | Extracting a block into its own file | `extract-block`; bytes move; rollback |
| 12-04 | Minimal splices, custom-config flags, and a real diff | one-line add-names; diff macro |
| 12-04 | The browser walkthrough, and what it caught | Playwright E2E; `done_url`; `shared_definition` |
| 12-04 | Lifting the http-level directives, once | `lift-shared` into `conf.d/` |
| 12-04 | The block card, rewritten around the certificate | de-duplicated hosts; link icon; green outline |
| 12-04 | The block card, focused on the block | per-name coverage glyphs; Configuration card gone |
| 12-04 | The attention list, and the layout bug under it | attention table; file view out of the card grid |
| 12-05 | "I already lifted it" | panel always on; `needs lift`; Done for a failed automatic step |
| 12-05 | Disable, restore, renewal and recent errors | reversible site toggles; archives; timer/log visibility |
