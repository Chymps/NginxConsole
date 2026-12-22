# Archived build log — 2026-12-03 to 2026-12-05

These entries were moved verbatim out of `NOTES.md` on 2026-12-05, because they record the *why*:
what was tried, what broke, and how each defect was found. It is **not** current — `NOTES.md` states
the present, `REVIEW-2026-12-05.md` lists open defects, and `DESIGN.md` is the specification. (The
old preamble — how to run it, the deviations — now leads `NOTES.md`.)

Entries keep their original headings and chronological order. Where one says "previous section",
it means the entry above it.

## UI rework (2026-12-03, after the first review)

The first pass had a per-host cards overview that did not say what the numbers were about. The
shell is now shaped like a hosting dashboard, and the model underneath is site-centric:

- **Sites** are the unit, not hosts. `viewmodel.py` merges the two hosts' inventories into
  `sites -> server blocks -> domains`, so a vhost that exists on both hosts is one row, and a
  hand-written file like `planckly` is one site holding several blocks.
- **A switcher** in the sidebar (also `/` or Ctrl-K) jumps straight to any site, filtered as you
  type; the current site is shown as the switcher label.
- **Global search** in the top bar (`/search?q=`) covers site names, file names, server names,
  certificate names and SANs, grouped by kind.
- **`/sites/{site}`** is the project page: every server block on every host with its `listen`,
  `proxy_pass`, location count, and every `server_name` as a chip; a domains table that says
  whether each name is actually in the certificate; and the header facts (upstream, max body,
  cert name, file).
- **`/domains`** is the flat table across both hosts: domain, site, host, listen, covering
  certificate, days left.
- The overview now leads with counts and alerts, then the site list, host health and a domain
  preview.

`dev/smoke.py` covers the new pages too: it opens the first site from `/sites`, asserts the server
blocks render, and loads `/domains` and `/search`.

Not done yet: arrow-key navigation inside the switcher (Enter opens the first match), fuzzy
matching (the search is a substring test), and per-domain actions (`add names` lives on the site
page).
## Navigation and the add-names dialog (2026-12-03, second UI pass)

- **Breadcrumbs on every page**, rendered by the shell from `request.url.path`, so no page can forget
  them: `Overview / Sites / <site>`, `Overview / Jobs / job 1a2b3c4d`, `Overview / Preview`. Pages with a
  nicer name pass `crumbs_here`.
- **Add names is a modal** (`<dialog>`) on the site page instead of a separate form page. The trigger
  is a link (`?add=1`) that JavaScript upgrades to `showModal()`, so without JS the same URL renders the
  page with the dialog already open (`open` attribute). A rejected name comes back from the POST as the
  site page with the dialog open and the error inside it (422), rather than a bare error page.
- The old `/sites/{site}/add-names` GET now 302s to `/sites/{site}?add=1`; the POST route is unchanged,
  so nothing that already links to it breaks.
- `dev/smoke.py` asserts the breadcrumb trail, the dialog markup, the redirect, and the 422-with-dialog
  behaviour.
## Multi-block sites (2026-12-03, after the review)

A managed file is no longer "one block, one certificate". The helper now models a file as one or more
server blocks, each with its own header group (`# block:`, `# names:`, `# upstream:`, `# max-body:`,
`# cert-name:`) and its own lineage, and the console drives all of it:

| You want | Helper | UI |
|---|---|---|
| a new file | `add NAME PORT` | Sites → add a site |
| another block in an existing file | `add-block SITE NAME PORT [--alias]` | site page → *add a server block* |
| more names in one block | `add-names SITE --block B NAME...` | site page → *add names to this block* |
| a certificate for a block | happens inside the two commands above | same |

Design notes:

- **`add-block` appends**, it never re-renders the file: existing blocks stay byte-identical, which is
  asserted in `tests/helper/test_blocks.py`.
- **`add-names` splices one block** (`_splice`) and leaves every other byte alone, so a hand-edit
  elsewhere in the file cannot be lost by an unrelated change.
- **`--block` is required once a file has more than one block** (exit 2 `block_required`); a single-block
  file still works without it, so every old command line keeps working.
- **Certificates are per block** (`cert-name` = the block's primary). A block whose lineage is named after
  something else, or shared with another block, is refused for `add-names` (`cert_not_owned`) — expanding
  a shared lineage from the UI would silently change another site's certificate.
- `add` now writes the same per-block header, so a file created from the UI and one created from the CLI
  look alike. The body is still byte-identical to the bash tool's template (`test_parity.py`).
- The site page shows, per block: names, upstream, certificate, and whether every name is actually in
  that certificate; plus a separate "what nginx reads" section with the raw blocks per host.

Still CLI-only, by design: removing a name, deleting a block, deleting a site, deleting a certificate.
## Fixed after the live review (2026-12-03)

- **Splicing block 0 deleted the file header.** `add-names` on the first block replaced the
  file from byte 0, which removed `# managed-by:` and `# site:` — the file then reported as
  `not_managed`, and every later edit refused it. `Site.file_header_end` now marks where the
  file header ends and the first block's header begins; two regression tests cover it
  (`test_add_names_on_the_first_block_keeps_the_file_header`, `..._after_a_splice_...`).
- The `dev/fake-root` is kept across restarts for interactive review: start with
  `NGINX_CONSOLE_KEEP_FAKE=1`. Without it the harness rebuilds the tree, which is what the
  automated smoke wants but what makes a hand-built demo vanish.
## The site page shows the file itself (2026-12-03)

The per-host section that re-shaped the blocks (`listen`, location count, `proxy_pass`, name chips)
was a derived view of data already on the page — the Blocks panel and the Domains table say the same
things, better. It is now **`File contents`: the raw vhost text, read-only, one collapsible per host**,
with that host's block count and byte size in the summary. `inventory --json` carries it as
`raw` / `raw_bytes` / `raw_truncated` (capped at 64 KB). No secret can be in there — the helper only
ever writes certificate *paths* — but the cap keeps a pathological file out of the snapshot.

Two bugs surfaced while doing this, both from the review:

- **The job runner rebuilt `ChangeRequest` by hand and dropped `block`**, so `--block` never reached the
  helper: every apply on a multi-block site failed with `block_required`, while single-block sites kept
  working and hid it. `ChangeRequest.from_args()` is now the only rebuild path (runner and apply both
  use it), with round-trip tests.
- `add-names` on block 0 used to delete the file header (fixed in the previous commit).
## The `.conf` suffix is a convention, not a rule (2026-12-03)

`include /etc/nginx/sites-enabled/*;` loads **every** entry, extension or not — `planckly` is the proof,
it has never had a suffix. Three places in the helper assumed otherwise and are fixed:

- `sites()` now records the file **in `sites-available`** as the editable path, whatever the enabled
  entry is (symlink on the hosts, hard link or copy on the dev box). Editing the enabled entry used to
  break the link on Windows.
- `enable()` takes the file's own name and refuses to unlink its own target, instead of rebuilding
  `primary + ".conf"`.
- `apply_file()` writes the path it was given; it no longer derives one from the site name — which would
  have created a second `<primary>.conf` next to a renamed file and broken `nginx -t` on duplicate
  `server_name`.
- `find_site()` matches the file name with **or without** the suffix, so a renamed managed file stays
  reachable by name.

Two tests cover it: a managed file called `plain` is edited in place (no `plain.conf` appears), and a
site can be looked up by either name. New files the helper creates still use `<primary>.conf`, which is
the existing convention on these hosts.
## Domains table shows the certificate, and can issue one (2026-12-03)

- **No `.conf` on new files.** `site_path()` writes `sites-available/<primary>`, matching
  `planckly` and the Debian convention. Existing `<name>.conf` files are left alone; discovery was
  already suffix-agnostic (previous section).
- **The column is now `SSL certificate`**: the lineage whose SANs actually contain that domain, not
  a yes/no against the block's own cert. A name covered by a shared lineage shows that lineage's name;
  an uncovered name shows `not covered`.
- **Uncovered names get an `issue certificate` button.** It opens a confirm dialog that states the
  consequence: one certificate covers **every** name in the block (listed as chips), named after the
  block's primary. With one name there is nothing to warn about; with several the warning is explicit.
- **New helper action `issue-cert SITE --block B`.** Needed because `add-names` refuses
  (`nothing_to_add`) when the names are already in the block but no lineage covers them — a deleted
  certificate, or a vhost pointing at a lineage that was never issued. It reuses a covering lineage,
  expands one that exists but is short, or issues a fresh one, then rewrites that block only.
- UI tests live in `tests/helper/test_blocks.py` (missing lineage, reuse, `--block` required) and the
  browser path is driven end to end by removing a lineage and issuing it back through the dialog.
## Site page: block cards, routes, Configuration last (2026-12-03)

Each managed block is now its own card showing, in order:

- **Domains covered** — the block's `server_name`s as chips.
- **SSL certificate** — the lineage name plus `covers every name` or `N name(s) not covered`, and an
  `issue a certificate` button whenever a name has no covering lineage.
- **Routes** — every `location` with its modifier and path, where it points (`proxy_pass`, `return`,
  `root`, `alias`, `try_files`) and which directive it is. A block with no location says so.
  `inventory --json` gained `location_list` per server block; the parser reads it from the
  comment-stripped body, so a `return 200 "ok\n"` reports its status code, not the quoted text.
- Footer: `add names`.

Configuration moved below the cards, and the Domains table stays at the top (it is the per-name view;
the cards are the per-block view). Blocks are merged by name across hosts and remember where they were
seen (`on api01, api02`), so a file that differs between hosts shows one card per block, not two.
## One page instead of two listings (2026-12-03)

`/sites` and `/domains` are gone. The overview now carries both sections with their own filters
(`/?site=…`, `/?domain=…`), because the two lists were only ever a click away from the page that
already summarized them:

- **Sites** as cards: names, certificate, block count, hosts, flags, and an `open` link to the detail
  page. The filter matches a site name, a file name or any of its domains.
- **Domains** as a table capped at 60 rows with a `showing X of Y` note, the `SSL certificate` column,
  and a **site column that links to the detail page**.
- The stat tiles are no longer links to the removed pages.

The site detail page keeps working (`/sites/{key}`), and its breadcrumb is now `Overview / <site>`
instead of `Overview / Sites / <site>`. Sidebar navigation lost the two entries; the switcher and the
top-bar search are unchanged. Smoke asserts `/domains` returns 404 so the removal cannot quietly come
back.
## A site is its file; block cards everywhere (2026-12-03)

- **Identity is the file name.** `_site_key` used to prefer `managed_info.site` and otherwise the
  first HTTPS `server_name`, which named the hand-written file `planckly` after
  `loyalty.game.planckly.com`. It is now the file's basename, full stop: `planckly`, `app.planckly.com`,
  `promocue.planckly.com.conf` (that fixture kept the old suffix on purpose). Every `server_name` is a
  *domain of* the site, never the site. The switcher, the overview grid, `/sites/{key}` and the helper
  lookup all agree because they all key on the same thing.
- **Block cards render for hand-written files too.** They are synthesized from the file's own HTTPS
  server blocks (names, upstream from `proxy_pass`, certificate from the `ssl_certificate` path, and
  the routes from `location_list`). Actions stay absent on those cards with an explicit
  `hand-written file — add names with the CLI`, because the helper refuses to edit a file it did not
  write; managed blocks keep `add names`, `issue a certificate` and `add a server block`.
- The overview keeps its site grid, and the smoke now asserts it, asserts `planckly` is reachable by
  its file name, and asserts that its page offers no edit dialogs.
## Renaming the `.conf` suffix away (2026-12-03)

`script/nginx_rename_site.py` is a host CLI, deliberately **not** wired to the console — it moves a
file and repoints a symlink, which is not something to trigger from a browser:

    sudo /usr/local/sbin/nginx-rename-site --dry-run     # plan, change nothing
    sudo /usr/local/sbin/nginx-rename-site --apply       # rename + repoint + nginx -t + reload
    sudo /usr/local/sbin/nginx-rename-site --apply --site <file>   # one file only

Per file it renames `sites-available/<name>.conf` → `sites-available/<name>`, recreates
`sites-enabled/<name>` pointing at it, and runs `nginx -t`; a rejection puts both back and does not
reload. It takes the helper's lock, so it cannot race an `add`, and it skips anything already without
the suffix or whose target name is taken (`conflict`, reported, no change).

The console shows an amber **⚠ next to a site whose file still ends in `.conf`** (overview card and
site page), and clicking it opens a dialog with the commands and exactly what the script does and does
not touch. Nothing in the UI can run it: `?rename=<site>` only opens the dialog, so it also works with
JS off.

Eight tests cover the script on a fake root: dry run changes nothing, apply renames and repoints, the
contents stay byte-identical, plain names are untouched, a rejected `nginx -t` rolls both back, a
conflict blocks only that file, reload happens only when something changed, and `--site` narrows the
work.
## Dialogs that would not close (2026-12-03)

Reported: in the rename popup neither the × nor the `close` button did anything, and Esc did nothing
either. Three separate mistakes, two of them mine and the third introduced while fixing the second:

- **A `return` inside the script's only IIFE.** `app.js` looked for the job log and, finding none,
  left the whole file. Only the job page has a `#log`, so on every other page — the overview, the
  site page, anywhere a dialog exists — the dialog wiring further down never ran. The buttons were
  dead because no handler had ever been attached to them.
- **A dialog the server renders `open` is not a modal.** `?rename=` has to render `open` so the link
  still works with JS off, but such a dialog has no backdrop, ignores Esc, and leaves the page behind
  clickable. The script now promotes it on load with `removeAttribute("open")` + `showModal()`, so the
  no-JS path is unchanged and the JS path is a real modal.
- **Two copies of app.js on the job page.** `job.html` included the script while `base.html` already
  did, so every handler was registered twice and the second `showModal()` throws `InvalidStateError`.

`app.js` is now three init functions called unconditionally at the bottom (`initSwitcher`,
`initJobLog`, `initDialogs`), so an early return can only leave the widget it belongs to. Closing a
dialog also drops `?rename=`/`?add=`/`?issue=`/`?addblock=` from the URL, so a refresh does not reopen
it while a `?site=`/`?domain=` filter survives; a backdrop click closes it; and focus lands on the
first field when the dialog has one.

No HTTP test can reach any of this, so `tests/app/dialogs.test.mjs` runs the **real** `app.js` against
a small DOM shim in Node and `tests/app/test_dialogs_js.py` calls it from pytest (node must be on
PATH; it is not skipped on this machine). The fixture has no `#log` — the page shape that caused the
bug — and 14 checks cover promotion to modal, ×/cancel/footer-close, the trigger opening instead of
navigating, a backdrop click closing while an inside click does not, and the URL being cleaned while
other parameters survive. Against the previous `app.js` 11 of them fail; against this one all pass.
Smoke adds the HTTP half: the asset is served, every page includes it exactly once, and every dialog
carries a close button.
## React was considered and declined (2026-12-03)

Asked to replace the browser UI with React. The answer was "keep vanilla JS", so nothing changed and
this paragraph is the record: the front end stays server-rendered Jinja plus one 8 KB script. The
reasons it was not a close call: the console's facts (which certificate covers which name, which block
owns a lineage) are computed in `viewmodel.py` and formatted server-side, so a React SPA would need a
JSON API that duplicates that surface; the CSP is `default-src 'self'` with no inline script, so every
piece of interactivity lives in one file by design; `?rename=` renders its dialog server-side so the
link works with JS off; and `smoke.py` asserts the real HTML a browser gets, which a SPA would replace
with JSON assertions. The recorded decision in `DESIGN.md` §2 (React + Vite in the *replaced* column)
stands.
## Packaging: the `deploy/` tree (2026-12-03)

`deploy/` exists now: `nginx-console.service`, `sudoers`, `nginx-console-backup.{service,timer}`,
`backup.py`, `nginx-console-admin`, `bundle.sh`, `install.sh`, `make-lock.sh`, `requirements.in`,
`requirements.lock`, `config.example.json`, `vhost-snippet.conf`, `README-host.md`; `RUNBOOK.md` sits
at the root. Four deviations from `DESIGN.md`, all of them recorded there too:

- **Five sudoers commands, not three.** `add-block` and `issue-cert` arrived in the multi-block work
  and §4's list predated them, so the two would have failed on the hosts with "sudo: a password is
  required" — which reads like a credentials fault, not a packaging one. `tests/deploy/test_sudoers.py`
  now builds the argv `helper_argv()` really produces for every action and asserts the pattern set
  allows it, so the file cannot fall behind the code again.
- **`backup.py`, not `backup.sh`.** The "exactly three members, 0600, replace-not-duplicate,
  31 days out / 29 days kept" contract is worth executing, and bash cannot be tested on this dev box
  (no WSL distro with bash, no git-bash). `DESIGN.md` §8 renamed.
- **`nginx-rename-site` ships too.** It is installed next to the helper and is *not* in sudoers: it is
  a host CLI, never reachable from the console.
- **The vhost snippet drops the websocket upgrade headers.** The console's only stream is SSE, which
  needs no `Upgrade`, so referencing `$connection_upgrade` would keep the vhost dependent on the map
  declared inside the `planckly` site file. `DESIGN.md` §8 step 2 and the §9 risk row now say so.

`requirements.lock` is generated by `make-lock.sh`, which downloads the *target-platform* wheels
(cp310, manylinux2014_x86_64) and hashes what it got — 26 packages, no `pip-compile`.

**What was actually run.** In a throwaway Ubuntu 22.04 container (bash 5.1, Python 3.10.12, sudo
1.9.9, systemd 249), not by eye:

- `bash -n` on `install.sh`, `bundle.sh`, `make-lock.sh`;
- `visudo -cf deploy/sudoers` → parsed OK;
- `systemd-analyze verify` on all three units → exit 0, both from the repo and from
  `/etc/systemd/system` after installation;
- `bundle.sh` built a real tarball: **38 MB unpacked** against the 80 MB budget, 26 hashed wheels,
  and deterministic modes (the Windows checkout hands out 0777, so the tarball is 0644/0755);
- `install.sh` ran end to end with a `systemctl` stub: staged into `/opt/nginx-console.new`, swapped,
  helper and `nginx-rename-site` installed 0755, sudoers 0440, units 0644, `config.json` created
  0640 `root:nginxadmin` from the example, admin CLI 0700, README written, `migrate` skipped because
  the secrets are absent — and a second run kept `/opt/nginx-console.prev` and left `config.json`
  untouched;
- the installed tree imports (`fastapi`, `psycopg`, `segno`, `pyotp`, … all of them) against
  `vendor/` under Python 3.10 with `env -i`, and
  `/root/work/nginx-console/bin/nginx-console-admin --help` works with no `PYTHONPATH` at all;
- 33 tests in `tests/deploy/` cover the units, the sudoers↔code contract, the README↔`install.sh` path
  set in both directions, the backup job on a fake root, the admin wrapper and the packaging inputs.

**What is still unproved**, because a container has no systemd and no database: the unit actually
starting under systemd, `migrate` against the real Postgres, the helper's `sudo -n` path, and the
service answering behind nginx. Those are exactly phase 6's first four steps, which is why phase 6 is
still marked host-only.
## Overview: hosts as a table, and buttons that look like buttons (2026-12-03)

Five requests, and two bugs found while testing them.

**Hosts is a table.** Seven columns — host, nginx, sites, certificates, next expiry, queue, last
seen — with each host's state as tags on its name (`never checked in`, `stale`, `config drift`,
`inventory failed`, `nginx -t fails`). The queue column is new and needed a query
(`jobs.queue_by_host`): it is the only place the overview can show work waiting on a host whose
console is down, since that host's row is otherwise just a timestamp. `viewmodel.load` attaches the
counts to the cards, and a host that has never published still shows its queue.

**A help icon explains the table, including why there is no "add host".** It says what the two
halves of a row are — the roster from `config.json`, and the last inventory that host published —
that every instance publishes only its own row and can read everyone's, and why adding a host is
not a browser action: the roster is also the apply-target list, a change queues one job per host,
and each instance claims only jobs for its own `host_id`; a host added here could be a machine that
never claims the work, and any deployment that merely pointed at this database would start
receiving jobs. It ends with the operator's command (`sudoedit` + restart). `?help=hosts` renders the
dialog open, so the link works with JS off, the same way `?rename=` does.

**"one host only" now says which host.** Built from a new `SiteView.missing_hosts`: configured hosts
that are *reporting* but do not have the site. Two consequences worth knowing: a single-host cluster
(`dev`) no longer tags every site, and a host that has published nothing does not either — its own row
says `never checked in`, and repeating that on twenty cards would bury the real findings. The old
behaviour came from `on_both_hosts` being `len(site.hosts) > 1`.

**Buttons are title case, with an icon.** Add Site, Sign Out, Open, Clear, Open Job, Apply on Every
Host, Add Server Block, Add Names, Issue Certificate, Cancel, Preview, Preview and Issue, Create
Invite, Reset Access, Enable/Disable, Set Password, Sign In, Go to Sign In, Overview, Close. The icons
are inline `<svg>` in `templates/_icons.html` — `currentColor` stroke, no sprite, no icon font, no
inline `style`, so the CSP does not move. Writing them turned up a real defect: `<button
class="primary">` had **no styling at all**, because `.button.primary` only matched elements carrying
`.button` — so the apply button and every dialog's submit were browser defaults sitting next to
styled `a.button`s. One base rule now covers `button, .button`.

**Clickable text underlines on hover**, except the chrome that already has its own hover affordance:
`a.button`, the switcher, nav rows, the stat tiles, search hits and the logo.

**Two bugs found on the way.**

- **`add-names` was broken on every site whose file still ends in `.conf`.** The console validated the
  site argument as a *domain*, so `promocue.planckly.com.conf` came back 422 with "…is not under
  planckly.com" — on exactly the files the rename hint exists for. `check_site` now validates it as a
  file name (no separators, no leading `-`, no `..`) and leaves the resolution to the helper, which
  already matches the primary, one of the names, the file stem, or the stem minus its suffix. The same
  fix applies to `add-block` and `issue-cert`; a *block* is still validated as a domain, because a
  block is named after its primary.
- **The smoke trusted "the first site link".** That was `/sites/new` half the time and a hand-written
  file the rest of it, so it now picks the first site whose page really offers add-names. Its
  apply-readiness checks also grepped for the old lower-case label in four places — the label lives in
  one constant now, and the run asserts the title-case text.

Dev only: the fake root's certificate dates are now relative to today (89/55/17/63/−40 days) so the
overview keeps showing one healthy, one expiring and one expired certificate instead of ageing into
"everything expired" in 2027.

Evidence: 230 tests (11 new), `ruff` clean, `dev/smoke.py` green over the whole walk. Smoke now
asserts the seven host columns, the help trigger and dialog plus the server-side `?help=hosts` open,
the shared `button, .button` rule, the hover-underline rule and its button exception, the title-case
labels (and the absence of the old ones), and that icons are present per page.
## Working loop: run the smallest thing that can fail (2026-12-03)

Asked to stop running the whole suite on every change. Measured on this machine (16 cores):

| target | serial | `-n auto` |
|---|---|---|
| `node tests/app/app_js.test.mjs` | 0.1 s | — |
| `pytest -q tests/app/test_validate.py` | 0.6 s | — |
| `pytest -q tests/app` (70 tests) | 0.9 s | — |
| `pytest -q tests/deploy` (33 tests) | ~2 s | — |
| `ruff check .` | 0.0 s | — |
| `pytest -q tests/helper` (80 tests) | 72 s | **13.5 s** |
| whole suite (230 tests) | 71 s | **15.1 s** |
| `dev/smoke.py` | ~90 s (it polls and sleeps on purpose) | — |

The helper suite is the whole cost: 80 tests that each build a fake root and run the real helper
with stub `certbot`/`openssl`/`curl`/`dig`, so every one is a process spawn. The browser-side
tests are 0.1 s, which is why splitting `app.js` into modules would not speed the loop up — it
would only make the harness load modules instead of one file.

**The rule: per edit, run the smallest target that can fail. Full suite + ruff + smoke once, at
the end of a batch, before the commit.**

| if the change touches | run |
|---|---|
| a route, viewmodel, template, CSS or `app.js` | `pytest tests/app` + `node tests/app/app_js.test.mjs` |
| `script/nginx_add_proxy.py` | `pytest -q -n auto tests/helper` |
| `deploy/` | `pytest tests/deploy` |
| anything user-visible, before a commit | `dev/smoke.py` |

Both things that were left open are now in:

- **`pytest-xdist`**, pinned in the new `requirements-dev.txt` with the rest of the dev tooling.
  `-n auto` takes the helper suite from 72 s to 13.5 s and the whole suite to 15.1 s, which makes
  running everything at the end of a batch cheap. All 230 pass in parallel — these tests were
  already isolated by `tmp_path`, and none of them share the fixed fake root under `tests/`.
- **The dev server reloads itself.** `devserver.py` now starts uvicorn against
  `dev/reload_app.py` with `reload_dirs=["src"]`, so a route or viewmodel edit is picked up in a
  second or two and only the one-time setup (fake root, migrations, dev users) is skipped. `src/`
  only, deliberately: the fake root is inside the repo and the helper writes all over it, so
  watching the whole tree would restart the server on every job. `--no-reload` still gives a
  server that stays put.
  - The reloaded child is a fresh process that imports `dev/reload_app.py` and never runs `main()`,
    so the Windows `WindowsSelectorEventLoopPolicy` had to move into that module — without it the
    child came up on the Proactor loop and psycopg refused to connect, which looked like "the
    reload killed the server".
  - Run it detached and unbuffered: `.venv\Scripts\python.exe -u dev\devserver.py`, started with
    `Start-Process … -RedirectStandardOutput $env:TEMP\nginx-console-dev.log`. As a child of this
    harness's background jobs, the server died at the first reload (the job exited the moment the
    reloader restarted its child); as a detached process it survives, and `-u` means the log has
    the current line rather than a buffered one.
## Overview: every domain, filtered in the browser, soonest expiry first (2026-12-03)

- **The 60-row cap is gone.** The overview renders every domain the two hosts know about; the old
  `showing X of 60` note went with the cap.
- **Sorted by expiry, soonest first.** `_expiry_key` in the route: ascending `days_left`, and a domain
  with no covering certificate last, because it has no date to sort by. Sorted in the route rather
  than in `viewmodel`, so the site page keeps its stable alphabetical order.
- **The filter is client-side.** `initDomainTable` matches `data-search` (domain, site, host,
  certificate) on `input`, shows the first 15 matches, and rewrites the count line —
  `showing the first 15 of 25 domains — filter to narrow it`, `11 of 25 domains match "shop"`,
  `"zzz" matches no domain`. Enter in the field is intercepted, so nothing reloads.
- **Without JS it still works.** The form stays a real `GET` (`?domain=` filters server-side, exactly
  as before) and the page ships every row plus `25 total` in the section head, so the count is there
  even before the script runs.
- **Dev fixture:** a second managed site, `bulk.planckly.com`, with 18 names on one block. The fake
  root only had 7 domains, so the 15-row page and the filter could not be reviewed locally at all.

Evidence: the Node DOM test now covers the table — 15 of 20 on load, an 11-match filter, no matches,
clearing, host-column matching, and Enter not submitting (24 checks). `APP_JS=` makes the same script
run against a different app.js, which is how the new checks were proved to fail: **9 of the 10 table
checks fail against the previous app.js**, and all 24 pass against this one. Smoke asserts that every
domain is rendered (rows == total), that the expiry column is ascending with undated rows last, that
the table's ids are present, and that the no-JS count line is in the HTML.
## `app.js` is now four modules (2026-12-03)

The reason was not test time — the browser suite is 0.1 s — but *reading*: editing one widget meant
loading a 261-line file first, every time. Split by widget, one plain script per file, still no build
step:

| file | lines | loaded by |
|---|---|---|
| `static/js/switcher.js` | 86 | every page |
| `static/js/joblog.js` | 34 | every page |
| `static/js/dialogs.js` | 93 | every page |
| `static/js/domains.js` | 59 | the overview only, through a new `{% block scripts %}` |

`static/app.js` is gone. Three rules keep it both splittable and reversible, and each is a test:

- **Every file is a self-contained IIFE that calls its own init** and may return early. A page
  without that widget can no longer take the others down with it — which is exactly the bug that
  started this (one file, a top-level `return` in the job-log block, dead close buttons everywhere).
- **No `import`/`export`/`require`**, so the split stays reversible with `cat`:
  `cat static/js/{switcher,joblog,dialogs,domains}.js > app.js` produces one working script.
  The test writes that concatenation to a scratch file and runs `node --check` on it, so the
  merge-back is proved to work today rather than remembered as an intention.
- **Each file stays under 120 lines** (asserted), so the "read it all before editing" cost the split
  was meant to remove cannot creep back.

`tests/app/app_js.test.mjs` now loads the four modules into one vm context in page order — the same
set the overview page loads — and its 24 checks are unchanged. `APP_JS=<file>` still points the run
at a single file, which is how it stays honest: with `APP_JS=static/js/domains.js`, **11 of the 24
checks fail**, so the harness genuinely covers all four modules.

Smoke asserts the new shape: all four files are served, the three shell modules appear exactly once
on every page, `domains.js` appears once on the overview and **not** on the site page, and the job
page still gets the shell exactly once (the duplicate-include bug that made handlers fire twice).

Measured: 235 tests in ~13 s with `-n auto`, `ruff` clean, `dev/smoke.py` green.
## Confirm before queueing, and a preview timeline (2026-12-03)

Four things from reviewing the overview, the add-block dialog and the preview page.

**One tag, not two.** A hand-written site showed `hand-written` twice — a grey type tag from the
template and an amber `hand-written` *flag* from `_site_flags`, which said the same thing in a
different colour. The template keeps the type tag; flags are warnings only now.

**The upstream dropdown shows the address and the alias**: `192.168.1.5 (api01)` rather than
`Server 01 (api01)`, and `localhost (this host)`. The label is configuration, so this changed in
`deploy/config.example.json` and the dev harness, not in a template.

**Preview now renders, then confirms, then queues.** The first click used to enqueue dry runs on
every host at once — a full process for something the user expected to *read*. `vhostrender.py`
renders the exact text by importing the helper and calling its own `render_file`/`render_block`
(no subprocess, no root, nothing written), and `confirm.html` shows it: the new file for a site,
the block to append for a server block, a note for the two changes that touch no file. Only
**Proceed to Preview** queues the jobs. A test asserts the rendered text is byte-identical to what
the helper's renderer produces, so the confirm page cannot drift from the tool.

**The preview page is a per-host timeline.** Six steps — prerequisites, certificate, vhost,
`nginx -t`, reload, probe — each a row whose detail pane sits to its right and opens on click
(`preview.js`, progressive: every body is server-rendered, so without JS the whole plan still
reads). A step that needs the operator is highlighted amber with a **your action** tag; today that
is DNS: the pane shows `sudo nginx-add-proxy prepare <name>` and the exact
`_acme-challenge.<name> CNAME <target>` record to create. The command lines come from the helper's
own `Context()`, so they name the binaries and the acme hook it will really use, and a failed step
says which one failed and marks the rest skipped.

Evidence: 15 new tests (`tests/app/test_steps.py`), the JS harness now drives the timeline too (29
checks, red against `preview.js` absent), smoke asserts the confirm text, that the first click
queues nothing, the six-step timeline, the highlighted manual step for an unregistered name, the
new dropdown labels and that only one `hand-written` tag renders. 250 tests, `ruff` clean, smoke
green.
## Labels explain themselves, and hand-written files stop pretending (2026-12-03)

- **`shared certificate` was a lie on hand-written files.** The template rendered it whenever
  `block.cert_owned` was false, and the viewmodel sets that for every block it *synthesises* from a
  file the helper never wrote — so the planckly page tagged both its blocks "shared certificate"
  while each showed its own lineage. The tag is now gated on `site.managed`: only a managed block
  whose lineage really is shared (another vhost references it, so expanding it would rewrite that
  site's certificate) gets it.
- **Every label carries a one-line explanation on hover.** `templates/_labels.html` holds one HELP
  dictionary and three macros (`tag`, `pill`, `flag`), so the wording lives in one file instead of
  ten templates: `managed`, `hand-written`, `shared certificate`, `covers every name`, `stale`,
  `config drift`, `never checked in`, `queued`/`running`/`succeeded`/`failed`/`cancelled`, the
  timeline's `manual`/`pending`/`skipped`, `expiring`/`orphan`/`no renew hook`, and the dynamic site
  flags (matched by prefix, since they carry a host name or a count). It is a plain `title`, so it
  works with no JS and no extra request.
- **Add Server Block no longer appears where it cannot work.** The button was rendered for every
  site while its dialog was only rendered for managed ones — so on planckly (hand-written, two
  blocks) the click did nothing and, with no dialog to find, became a navigation to `?addblock=1`.
  A hand-written site now shows `hand-written file — add blocks with the CLI` plus a **?** that opens
  a dialog with what actually works, because the honest answer is not "run add-block": the helper
  refuses a file it did not render. The dialog shows the command that fails (`not_managed`), then
  the two real options — give the names their own managed site, or edit the file and
  `nginx -t && systemctl reload nginx` — and says the console picks the new block up at the next
  inventory. `?cli=blocks` renders the dialog open, like `?rename=`.

Evidence: smoke asserts no `shared certificate` and no add-block button on the hand-written site,
the CLI note and its dialog, the server-side `?cli=blocks` open, and tooltips present on the
overview. 250 tests, `ruff` clean, smoke green.
## Registering a name is a button now (2026-12-03)

Adding a domain used to need a shell for one step: `prepare`. It is now a console action, and the
privilege model grew by exactly one narrow verb rather than by the script that used to do it.

- **`register NAME... [--dry-run] [--json]`** is a native helper verb. For each name: already in
  `registrations.json` → return the existing CNAME target and call nothing; otherwise one POST to
  the acme-dns endpoint, then a merge into `registrations.json` — atomic replace, 0600, sorted,
  with one timestamped backup. It never touches nginx, never issues a certificate and never reloads,
  which is the whole reason it is safe to hand to the service account.
- **Not `prepare`**: the helper `execv`s `nginx-add-proxy-legacy` for that, so granting `prepare`
  would grant the entire bash script, with no JSON contract and an argument surface that is not the
  one-validated-value-per-argv design. `register` is the narrower instrument; `prepare` stays on the
  human CLI and writes the same file, so the two paths are interchangeable.
- **sudoers** gains `/usr/local/sbin/nginx-add-proxy register *` — six patterns, and the replay test
  proves the six are exactly what `helper_argv()` can emit.
- **Console**: the preview's prerequisites step, when a name has no registration, shows
  **Register N Names** → `/register` (names, hosts, TOTP when the step-up window has lapsed) → a
  preview of the *register* action, whose timeline is its own three steps — check what is already
  registered, register with acme-dns, create the CNAME — the last one amber because it is the only
  step the console cannot do → **Register on Every Host**.
- **Dev harness**: registrations are answered from `dev/fake-root/acme-register/` (a directory:
  `<name>.json` per name, synthesised fallback) so the flow runs locally without acme-dns. The
  smoke walk registers `demo.planckly.com` through the browser and asserts the target landed in
  `registrations.json`, then resets that one entry so the next run has something to register again.

Evidence: 9 helper tests — all nine fail against `git show HEAD`'s helper and pass against this one
(the file was restored and hash-checked afterwards) — plus the argv round-trip, four timeline tests
and the six-pattern replay test. 265 tests, `ruff` clean, smoke green.
## The change page is a run you start, not a form you fill in (2026-12-03)

The page confused the only person who reads it, so it was rebuilt around what actually happens.

- **It says what it is.** The host card heading is `Running on host: dev`, and one sentence under
  it states which of the two phases you are looking at: `Dry run finished. Nothing was written: no
  certificate issued, no file changed, nginx not reloaded. Begin Process runs it for real.` After
  starting, the same page says `Finished. These are the commands that ran on this host.` That
  sentence is the answer to "is this a dry run?" — the two phases share one page, so the page has to
  say which one it is.
- **`preview` and `succeeded` pills are gone**, along with `manual` / `your action`. A step now
  carries two facts that cannot be read off each other: `kind` (`auto` = the helper runs it,
  `user` = only you can) and `state` (`pending`, `done`, `failed`, `skipped`, `waiting`). The badge
  draws that: a number while it has not started, the **user icon in amber** or the **robot in blue**
  for a started step, a **green tick** when done, a **blue fast-forward** when skipped — each with a
  `title` saying which it is.
- **`Begin Process` sits at the top**, behind a dialog that asks for the one-time code when the
  20-minute window has lapsed (`?begin=1` opens it server-side, so it works without JS). It replaces
  the `Apply on every host` button that sat at the bottom and made the page look like a form.
- **No more CLI homework.** The DNS step shows the `_acme-challenge` record, offers **Register N
  names for me** for a name with no acme-dns registration, and has a **Done** button that re-queues
  the same dry run (`POST /changes/{group}/recheck`) so a record you just created is checked again.
  `sudo nginx-add-proxy prepare …` is gone from the page; the helper does the registration now.
- **The job link says what it is**: `Job log 38cc7f98`, aligned with `display: inline-flex`, with a
  `title` explaining that it holds the helper's full output, exit code and JSON result.

A real bug fell out of this: `POST /changes/{group}/apply` redirected to the *preview* group, so
after starting a run you were sent back to the plan and never saw what ran. It now redirects to the
apply group, which is the same page showing the run. That exposed a second one — the apply group
still offered `Begin Process`, and `POST …/apply` on an apply group would have queued the change
again (the DB's unique index would have refused the insert with a 500). Both are closed: only a
group whose jobs are all `kind = 'preview'` renders the button, and the route rejects anything else
with a 409.

Evidence: the step model's `kind`/`state`/`mark` table is unit-tested case by case (including that
every mark has a tooltip), `_run_state` is tested for queued/running/preview/apply/failed/cancelled,
and smoke asserts the host heading, the dry-run sentence, the tick and its tooltip, the `Job log`
text, the `?begin=1` dialog, the Register button on a user step, the absence of
`nginx-add-proxy prepare`, and — after starting — the run page saying `Finished` with done marks.
270 tests, `ruff` clean, smoke green.
## One click: the dry run, then the real run (2026-12-03)

Asked to auto-chain the real run once the dry run passes. That inverts the flow, so the pages moved
with it.

- **Begin Process is now the only authorization**, and it sits on the review page: the form shows the
  vhost text and the per-host steps (all pending), and one click with a TOTP code creates the whole
  chain in a single group — `preview(h1) → apply(h1) → preview(h2) → apply(h2)`, each apply depending
  on its own dry run. The queue's existing `depends_on` + sweep do the rest: a failed dry run cancels
  the real run and every later host, and the unique index `(source_group, host)` still makes a second
  real run per host impossible.
- **The page says which part of the chain you are looking at**, per host: dry run queued / in
  progress / failed, real run next / in progress / finished, or "the real run was cancelled because of
  it". The steps are drawn from the job that matters — the real run once it has started, the dry run
  before that — so the timeline never jumps between two sets of rows.
- **`POST /changes/{group}/apply` is gone.** It was the second click, and after the chain it would
  have queued the same change twice. `recheck` (the **Done** button on a step that needs the operator)
  now re-arms the whole chain with the same stored arguments, which is the "Done moves the process on"
  behaviour.
- **The chain exposed a real bug in the helper: the dry run never checked prerequisites.** All four
  actions returned from `--dry-run` *before* `require_prereqs`, so "the dry run passed" only meant
  "nothing exists yet" — and a chained run would have started a certificate call it already knew would
  fail. `require_prereqs` now runs before the dry-run return (which is what DESIGN §5.5 describes),
  so a missing record or registration fails the dry run with exit 3 and the full table, the chain
  stops, and the step that needs the operator is the one marked. Two helper tests that used an
  unregistered name with `--dry-run` now register it first — they were asserting the JSON shape and
  the lock, not the prerequisite rule.
- Dev fixture: `shop.app.planckly.com` is registered now, because the smoke adds it as a second block
  and the dry run has to pass for that; `demo.planckly.com` stays unregistered on purpose so the
  "this needs you" step still has something to show.

Evidence: the run-state table is unit-tested for every chain phase, smoke walks all four flows
(new site, unregistered name, register, add-block, add-names) through review → Begin Process →
chain → finished, asserts that a failed dry run cancels the real run, and asserts both jobs exist in
the group. 270 tests, `ruff` clean, smoke green.
## The code gate on Begin Process (2026-12-03)

`Begin Process` sat there looking ready while the one-time code field was empty, and the server was
the only thing that would have refused. `static/js/otp.js` now gates it: any form containing
`input[name="totp"]` keeps its submit button disabled until six digits are in the field, strips
non-digits as you type, and swallows Enter while the code is incomplete.

Deliberately one-way and progressive: the server renders the button **enabled**, so with JavaScript
off the form still submits and the server validates the code exactly as before — a wrong code is
refused there, but an empty one never leaves the browser when the script is running. The same file
covers the register page and the **Done** form on a step that needs the operator, because both ask
for the same code in the same way.

Evidence: five harness checks (disabled at load, five digits not enough, six enough, non-digits
stripped, clearing it disables again), all of which fail with only `domains.js` loaded; smoke asserts
the review page carries `id="begin-submit"` and loads `otp.js`. 274 tests, `ruff` clean, smoke green.
## The code field ate pasted codes (2026-12-03)

Reported as "it isn't letting me enter letters or paste into it", and it was a real bug of mine:
`maxlength="6"` truncated a pasted `594 046` to `594 04`, the digit stripper then left five digits,
and the gate kept the button disabled — so a paste looked like it had been ignored. Many
authenticators show the code with a space or a dash.

- The field no longer truncates or rewrites what you type. It counts the **digits**, so `594046`,
  `594 046` and `59-40-46` all enable the button, and the value is normalised to digits at submit.
- If the field holds something that is not a code — the shared secret, a password — the button stays
  disabled and a note appears saying so, instead of the field silently emptying. That was the other
  half of the confusion: stripping non-digits made a pasted secret vanish.
- The harness fixture grew a `hidden` property, because the DOM treats `hidden` as a boolean and the
  shim was storing the empty string (a check was passing for the wrong reason until this surfaced).

Evidence: ten harness checks — five digits not enough, pasted-with-space enough, submitted without the
space, the secret refused *and explained*, typing a real code re-enables, clearing disables, dashes
accepted — plus smoke asserting the note exists on the review page. 274 tests, `ruff` clean, smoke
green.
## The DNS step, in one place, in the right order (2026-12-03)

Reported: **Register and Done were offered at the same time**, and the step needs to happen inline
rather than on another page.

- **The two buttons are now exclusive.** `steps.py` gives the DNS step `register` (names without an
  acme-dns registration) *or* `records` (registered names whose CNAME does not resolve), and the
  timeline renders Register **else** Done — never both. The sequence is: check → Register → the
  record appears with a **Copy** button → Done.
- **Register is inline.** `POST /changes/{group}/register` runs the helper's `register` synchronously
  on this host (one HTTP call to acme-dns, `registrations.json` written atomically, no nginx write),
  audits it, then re-arms the same change so the page comes back showing the record it just
  obtained. The `/register` page is gone; nothing navigates away from the run.
- **Copy buttons** (`static/js/copy.js`): each record carries one, `data-copy` holds the exact text
  and the label says "Copied" for a moment. Without JS the record is still on screen as text.
- **Accordion layout**: the two-column grid is gone, so a step's details open *underneath* the step
  and use the full width — which is what the diffs, the command lines and the record rows needed.

Two bugs came out of doing this, both caught by tests rather than by luck:

- `change_register` and `change_recheck` built their host list from the group's **rows**, and a chain
  group has *two* jobs per host, so the re-arm asked for the same host twice. The unique index
  `(source_group, host)` refused the second apply — a 500 with a database error instead of a quiet
  double-apply. `_start_run` now de-duplicates the host list.
- The dev server's reloader missed two of my edits during this session (a route that 404'd and an
  old `_confirm`), which made both look like bugs in the code. The dev server is run with
  `--no-reload` now and restarted before a smoke run; the reload stays available, it is just not
  trusted to have happened.

Evidence: the step model is tested for both states of the DNS step (register-only when the name is
unknown, record-only once it has a target), `copy.js` has two harness checks (exact text, "Copied"
label), and smoke walks the whole sequence — Register present and Done absent, Register clicked,
the target and `data-copy` appear, Register gone and Done present, then Done re-arms. 280 tests,
`ruff` clean, smoke green.

## One registration for the cluster, and a table to read it (2026-12-03)

Two things: the DNS step now says per name what is missing, and a registration is shared instead of
made twice.

- **A table, not a sentence.** The step shows `Name | acme-dns registration | CNAME` with
  `registered` / `not registered` and `ok` / `no DNS entry found`. The old wording reused
  "registration" for two different things and printed `not found (no registration)`; the column
  header now says *which* registration, and the CNAME cell says what is missing rather than
  repeating the word.
- **One account per name for the cluster.** Registering on api01 and api02 separately is two
  accounts with two different fulldomains, and DNS can only hold one — the second host would fail
  its check forever. So `POST /changes/{group}/register` now: adopts a name the cluster already
  knows (from the sealed row); registers a name nobody has, with `register --share` so the
  credentials come back in a *synchronous* run that never reaches the jobs table; stores them in
  `acme_registrations` sealed with the app key; and enqueues an `adopt` job for every other host,
  chained in front of the new dry run.
- **The password never touches argv.** `register --adopt` reads the payload from **stdin**; the
  runner decrypts the row and writes it to the pipe. No password in `ps`, none in the job row, and
  the column is a Fernet token — verified in the dev database: 248 bytes of `gAAAAA…`.
- The migration also widens `jobs.kind` to allow `'adopt'`, which is a write but not a change phase.

Evidence: the helper has four new tests (share puts credentials *only* in the JSON, adopt writes
what it is given and calls nothing, a missing payload fails before writing, broken JSON is a usage
error); the sudoers replay covers `register --share` and `register --adopt` against the single
`register *` pattern; `seal`/`open_sealed` round-trip, refuse another key and are unreadable in the
row; the prereq table is asserted cell by cell, including that the confusing wording is gone; smoke
sees the table, `acme-dns registration`, `not registered`, `no DNS entry found` and then the record
with its Copy button. 282 tests, `ruff` clean, smoke green.

Honest limit: the two-host path is covered by the helper tests and the job wiring, not end to end —
the dev cluster is one host, so no `adopt` job is queued there. The first real two-host change
should be watched on the jobs page (one `adopt` job per other host, before that host's dry run).

## The running step stays open, and the page says when it is working (2026-12-03)

- **The current step is chosen by state, not by position**: waiting on the operator first, then the
  first step that has not run, and only for a finished chain the first one. Because the run page
  refreshes itself every 3 s, that selection has to be derived from the DOM each time — which is
  also why the old code was wrong: it tested for a `manual` class that had been renamed to `user`, so
  every page opened step 0. Two harness fixtures now pin both branches (one with a waiting step, one
  without).
- **A spinner next to the host heading** while any of that host's jobs is queued or running — the DNS
  check, a real run, an adopt job. It is a CSS-only spinner, static under
  `prefers-reduced-motion`, and it comes with the 3 s refresh that was already there.

## A way to issue a real certificate without touching production (2026-12-03)

The registration target in the dev harness is fabricated (`name.replace(".", "-")` + the acme-dns
suffix), so a CNAME created against it can never validate — the harness answers the check from a
file, not from DNS. That is by design, and it is worth being explicit about, so `TESTING.md` now
describes three levels: the stub harness (proves the code), a **staging** issuance on a test host
(proves the certificate: real acme-dns, real DNS, real certbot, Let's Encrypt staging), and Pebble
(offline, for CI later).

For level 2 the helper needed a seam, which is the only code change: `NAP_CERTBOT_SERVER`, either
`staging` (becomes `--staging`) or a URL (becomes `--server URL`), applied to both `issue` and
`expand`. sudo's `env_reset` keeps it out of production unless a host deliberately keeps it, which
`deploy/README-host.md` and the sudoers comment now say.

Evidence: three helper tests (no flag by default, `staging` → `--staging`, a URL → `--server URL` in
the right position in the argv), two harness checks for the step selection, and smoke asserting that
a host with a job in flight renders the spinner. 285 tests, `ruff` clean, smoke green.

## Dev DNS follows the registration, so Done gets you through (2026-12-03)

Reported: at level 1 (stubs), after **Register** the record was shown, but **Done** kept returning
`no DNS entry found` — stuck, and the vhost never written.

The cause was the harness, not the console: the `dig` stub answered only from
`dev/fake-root/cname.json`, and nothing ever writes to that file when the console registers a name
(the helper writes `registrations.json`). So the check could never pass, in any dev session, for any
name registered through the UI.

- The stub now answers from `cname.json` first — an explicit record always wins, which is how a
  *wrong* record stays testable — and otherwise from `registrations.json`. Pressing Register
  therefore makes the record resolve and the chain continues on its own: dry run passes, real run
  runs, `sites-available/<name>` appears (no `.conf`, the Debian convention the helper follows).
- The smoke now walks both halves: register → chain completes → vhost asserted on disk; and a
  deliberately wrong record → `no DNS entry found` + Copy + **Done** → fix the record → Done →
  chain completes → second vhost on disk. `reset_demo_site` clears both names' files, live dirs and
  registrations so a second run against the same server does not collide on `site_exists`.
- `tests/helper/test_stub.py` pins the fallback and its precedence (3 tests), because the whole
  level-1 walkthrough now depends on it.

`TESTING.md` level 1 says all of this, including the one-liner to make a record wrong on purpose.
287 tests, `ruff` clean, smoke green.

## One page, one group: the check happens where you are (2026-12-04)

Reported as "it almost seems like there are 2 screens, one with numbered tasks and one with the
actual tasks" — and it was: **Done started a new job group and redirected to it**, so the page you
were reading (the DNS step with its record and its button) was replaced by a fresh plan with every
step pending and a number.

- **A re-check stays in the same group.** `recheck` and `register` now enqueue into the group the
  page is already showing, so the URL, the cards and the open step survive. The unique index
  `(source_group, host)` needed a semantic change to allow it: `source_group` is now the *preview this
  run belongs to*, not the group, so a second run in the same group is legal while a second run for
  one preview is still impossible.
- **The step keeps its content while it is re-checked.** `_cards` tracks, per host, the newest row of
  each kind (for the phase sentence and the job link) *and* the newest row that has a result (for the
  steps). So the DNS step still shows its table, its record and its Copy button; only the button
  becomes a disabled `⟳ Checking…`. On success the ticks fill in and the chain moves on by itself.
- **When every host finishes, the page goes to the site.** `done_url` is set when nothing is pending
  and every host's real run succeeded, and the page carries a 2-second meta refresh plus an
  "Open the site" link — so a completed change lands on `/sites/<site>` instead of leaving you on a
  finished run.
- **Domains are newest first on the site page.** A managed change appends a name at the end of its
  `server_name` and a block at the end of the file, so the table sorts by that position, reversed: a
  name you just added is the first row, and a newer block comes before an older one. (Certificates
  cannot order this: every row on a site shares the site's certificate.)

Evidence: smoke asserts the re-check keeps the group id, that a finished change carries the refresh
to `/sites/demo.planckly.com`, and that the site page lists `api.planckly.com` — added last — as the
first domain row with the newer block above the older one. 289 tests, `ruff` clean, smoke green.

## A two-host rig, and the four bugs it found (2026-12-04)

The two-host behaviours could not be proved on one host, so `dev/hosts/` is now a real pair:
two Ubuntu containers, each with nginx, the console as `nginxadmin` and the helper as a root-owned
binary behind `deploy/sudoers`, sharing one Postgres and one "DNS" file. The site is the production
`planckly` file from api-server01, byte for byte plus three header comments so it parses as managed —
eight blocks, a default server, certbot's own comments, and a certificate shared by three blocks.
Only three things are stubbed: `certbot` (self-signed, real SANs), `dig` (a shared map) and
`systemctl` (reload nginx directly). The acme-dns stand-in mints a **new uuid per call**, because a
stub with a stable target would hide the very bug the rig exists to catch.

`dev/hosts/twins.py` drives it: review → Begin → the DNS step → Register on api01 → the adopt job on
api02 → both hosts finished → the new name in both hosts' domains table → every job comparing against
one target → and a shared certificate refused rather than taken over.

Four bugs, all fixed, three of which could not have been found any other way:

1. **The review page 500'd on a real host.** `vhostrender` used `spec_from_file_location`, which
   returns `None` when the path has no `.py` suffix — and the installed helper is
   `/usr/local/sbin/nginx-add-proxy`. The dev harness never noticed because its helper *is* a `.py`
   file, so the review step of **every** change was broken in production. Now an explicit
   `SourceFileLoader`; a test loads a helper copied to a suffix-less path.
2. **A hand-written block was named after the file.** The `# site: planckly` header made the first
   block's key `planckly`, so the console offered "Add names to planckly" and the server refused it
   as an invalid domain. `# site:` now only names a block when it is one of that block's names.
3. **A redirect block looked like a second owner of the certificate.** certbot's `listen 80` block
   has no `ssl_certificate`, so its cert name fell back to the block name and
   `_cert_owned_by_block` concluded the lineage was shared — refusing every `add-names` on the file.
   Blocks now record whether they actually have a certificate, and only those count as owners.
4. **A finished host still said "press Done".** The adopt job's sentence overrode the run's, so
   api02 reported "the registration is on this host now — press Done" while its chain had already
   finished. The adopt sentence now only wins while the real run has not started.

Also in this batch: `docs` for the rig (`dev/hosts/README.md`, what is real vs stubbed, how to reset,
how to fake a DNS record), and `TESTING.md` points at it as level 1.5 — the first level that exercises
two kernels.

Evidence: `docker compose up -d --build` + `twins.py` green (6 sections), the helper suite includes
the two new regressions (block naming, certificate ownership), 291 tests, `ruff` clean, single-host
smoke still green.

## Extracting a block into its own file (2026-12-04)

New verb `extract-block SITE BLOCK [--dry-run] [--keep-cert]`, a button on every block card (a
hand-written file's blocks are listed now too), and the whole thing through the chain.

- **The block's bytes move, not a re-render.** Its locations, `if` blocks, headers and comments are
  the reason it was hand-written; the new file is a managed header plus that text verbatim. Only the
  two `ssl_certificate` lines change, and only when the block gets its own certificate.
- **No downtime by construction.** Both files are written, `nginx -t` gates them, and the reload
  happens once. On a failed test both files are restored byte for byte, the new file and its enabled
  link are removed, the rejected file is archived — and the reload never happened, so the running
  config was never touched. The helper's lock covers the whole operation.
- **Certificates:** owned lineage → it moves with the block (`reuse`); shared → the new site gets its
  own (`issue`, which needs the usual registration + CNAME, so the DNS step appears); `--keep-cert`
  shares it deliberately. The old lineage is never re-issued: its SANs keep covering the moved names,
  which is harmless, and the console flags it as "also covered by <lineage>".
- **The old file stays**, header rewritten from the block that is now first (that is what
  `blocks_meta` reads, and getting it wrong would have described the wrong block). With no blocks
  left it is still valid and enabled — deleting a file remains a CLI act.
- `inventory` now reports every block for every site (`block_list`), not only for managed ones, which
  is what lets the console show a hand-written file's blocks and offer to move one; `blocks_meta`
  records whether a block has a certificate, which is what the ownership rule needed.

Evidence: nine helper tests (body preserved, header rebuilt, `--keep-cert`, unready name stops before
writing, `nginx -t` rejection restores both files, the last block leaves a valid file, name served
elsewhere refused, existing file refused, dry run writes nothing); app tests for the request type,
argv, validation and the overlap flag; the sudoers replay covers `extract-block` with and without
`--keep-cert`; smoke takes the dev host's hand-written `planckly` apart and checks the new file is
managed and the body survived. It also caught three wiring mistakes of mine (a route that was never
added, a missing import, and a summary that fell through to the issue-cert text), which is what the
smoke is for. 304 tests, `ruff` clean, smoke green.

## Minimal splices, custom-config flags, and a real diff (2026-12-04)

- **`add-names` edits one line.** It used to re-render the block from the simple-proxy template, so a
  block with its own locations, `if` blocks or CORS headers was silently rewritten into that template
  — losing exactly what made it hand-written. Now `add_names_to_block_text` rewrites the
  `server_name` line and nothing else, plus the `# names:` comment beside it (that comment is what
  `blocks_meta` reads, so leaving it behind would have shown the old names afterwards). The
  certificate is already right for both modes (`expand` keeps the lineage, `covered` needs nothing),
  so the apply path no longer re-renders either. A test compares every line before and after: exactly
  one may differ.
- **The block card says when a block is more than the simple proxy.** `block_features` notices extra
  locations, `if` blocks, `add_header`, `rewrite`, `return`, `access_log` and `proxy_hide_header`;
  `inventory` carries them; the card shows a "custom config" tag whose tooltip lists them and says
  changes edit only the `server_name` line.
- **The review page shows a git-style diff.** `vhostrender.preview_text` now returns the *whole file
  after the change* (parsing the inventory's copy of it with the helper's own parser and calling the
  helper's own splice functions), the route diffs it against what the host reported, and a `diff`
  macro renders additions green and removals red. A brand-new file is all additions. That is the same
  text the helper will write — it is built from the helper's functions, not a second implementation —
  and the preview proves the minimal splice in the UI: one green line, one red line.
- Two wiring mistakes of my own on the way: the header rewrite for a *later* block was rewriting the
  file header (renaming block 0), and the smoke had to learn the TOTP replay guard (a code is
  single-use per 30-second window). Both are now covered — the first by a test that adds a name to the
  second block of a file and asserts the first block's header is untouched.

Evidence: helper tests for the bespoke-body preservation and the feature flags, app tests unchanged
and green, smoke asserts `class="diff"`, a green `class="add"` line and the added name in the review
page, plus the extraction from the previous change. 311 tests, `ruff` clean, smoke green.

## The browser walkthrough, and what it caught (2026-12-04)

`tests/e2e/test_two_hosts.py` drives the two-host rig through Playwright: log in on both consoles,
open the production site, extract a block from its dialog, go through the DNS/registration step, land
on the new site, check the overview against both hosts, then add a name and watch the certificate
expand. It is skipped unless `E2E=1` (it needs Docker, a browser and ~20 s once the rig is warm).

Running the real UI found four things a request-level test could not:

1. **Extraction finished but never navigated.** `done_url` was empty for `extract-block` because the
   new site's name is the helper's choice (the block's primary), known only once the run has a
   result. The run page now reads `new_site` from the result and redirects to it.
2. **A block using its file's `log_format`/`map` cannot be moved.** `chat2` in the production file
   uses `log_format chatserver` and `$connection_upgrade`, both defined at the top of that file; the
   split file failed `nginx -t` with "unknown log format". Copying the definitions would collide with
   the original, so the move is now refused before anything is written, with the directive named
   (`shared_definition`), unless nginx.conf or a `conf.d` snippet already defines it.
3. **A `listen 80` redirect block claimed the site's certificate.** `cert_name` falls back to the
   block name for identification, and the card rendered that as "SSL certificate … covers every
   name" for a block with no `ssl_certificate` at all. `has_cert` now reaches the console in both
   payloads and such a block says "no certificate set on this block".
4. **The E2E process cannot talk to Docker** (the API is a named pipe, which this sandbox refuses to
   child processes), so the test verifies through the consoles — which is the point of a browser
   test anyway — and says in its docstring that resetting the rig is the caller's job.

Also learned and documented: playwright installs into `.playwright/` and needs `TEMP` pointed inside
the workspace on this machine, both of which the test sets up itself.

Evidence: the walkthrough passes (21 s warm), 316 tests, `ruff` clean, the single-host smoke green.

## Lifting the http-level directives, once (2026-12-04)

Extraction refused any block that used its file's `log_format`/`map`, and that refused the very block
the setup is for (`chat2`). New native verb `lift-shared SITE` moves those definitions out of the site
file into `conf.d/nginx-console-shared.conf`.

- **Safe because it is the same scope.** `log_format`, `map`, `geo` and `upstream` are http-level
  wherever they sit; the conf.d file is included inside `http {}` (before the sites) by the host's
  `nginx.conf`, so every site and block that used them keeps resolving them. Nothing is renamed,
  reordered or re-rendered, and the block texts are untouched.
- **One-time by construction.** After the move the directive exists exactly once, and the verb answers
  `nothing_to_lift`. A duplicate could not be loaded anyway, and a definition that already exists
  globally with *different* text is refused (`already_global`) rather than the tool picking one.
- **The usual gate.** Both files are written, one `nginx -t`, one reload; a failed test restores both
  and removes the conf.d file if it is new. It refuses (`include_missing`) when `nginx.conf` does not
  include `conf.d/*.conf`, because the lifted directives would not be loaded.
- The site page shows a "Shared directives" panel naming what the file defines, with a dialog that
  explains the move; then review → Begin Process as for every other change.

The E2E walkthrough now tells your story end to end: log in on both consoles, see the blocks (chat2
flagged `custom config`), **lift** the directives, **extract chat2** — which now gets a certificate of
its own because it shared api2's — land on the managed site, check the overview against both hosts, add
`promocue2.planckly.com`, and watch the certificate expand to cover both names on both hosts. 27 s.

Evidence: seven helper tests (moves both kinds, the split then succeeds, refuses without the include,
`nothing_to_lift` on a second run, `already_global`, `nginx -t` rollback, dry run writes nothing), the
sudoers replay covers the eighth verb, the smoke lifts on the dev host and then extracts, and the
browser test above passes. 324 tests, `ruff` clean, smoke green.

## The block card, rewritten around the certificate (2026-12-04)

- **`on api01, api01, api02, api02`** was two duplicates stacked: each host contributed the block
  once, and certbot's `listen 80` redirect block (same `server_name`) contributed it again. `seen_on`
  is de-duplicated while keeping order.
- **A block with no certificate** now says so and offers **Issue Certificate** for every name in it.
- **A partially covered block** lists exactly the names its lineage misses — in that block only, the
  site header no longer carries a "N name(s) not in cert" flag — and offers **Expand Certificate**.
  When the certificate is shared with another block the button is disabled, with a tooltip saying why
  (expanding it would re-issue for their names too; give the block its own certificate instead).
- **Sharing moved to where it belongs**: the header lost the `shared certificate` tag; the
  certificate line now carries a **link icon**, its tooltip lists the other blocks using that lineage,
  and hovering it **highlights those blocks** (`shares.js`, progressive — the tooltip works without
  it).
- **The routes table lost its KIND column**: the proxied target is now the thing you hover, and its
  tooltip is the mapping as written in the file (`detail`, the location's own directives), which is
  what tells two proxied paths apart. The dangling `upstream … · max body …` line is gone.
- **A complete block gets a green outline**: a certificate that covers every name and exists on every
  host the block lives on. Sharing does not stop it being complete — that is what the link icon is for.

The helper now reports each location's directives (`detail`), and a hand-written site's blocks carry
their `routes` too, so both kinds of file render the same card.

Evidence: viewmodel tests for the de-duplication, for sharing/completeness (including a certificate
missing on one host), harness checks for the highlight on hover/leave, inventory test for the mapping
detail, and the browser walkthrough asserts the link icon, the disabled expand, the uncovered chips,
the green outline, the missing KIND column and the hover highlight. 331 tests, `ruff` clean, smoke
green, walkthrough green (31 s).

## The block card, focused on the block (2026-12-04)

- **The Configuration card is gone.** It repeated what the block cards already say (upstream, max
  body, certificate, blocks, file) in a place nobody was reading, and its `not owned` tag was the only
  thing there that mattered — that now lives on the certificate line where it is used.
- **Per name, the card says whether it is covered**: a **shield** when the block's certificate lists
  it, a red **open lock** when it does not. So "this block has a certificate" and "this block's
  certificate covers its name" are two different statements, and the card shows both.
- **The certificate line is explicit about a partial certificate**: `doesn't cover this block`, with a
  note that the certificate is not missing, it simply does not list every name below. The
  "N of M name(s) not covered" list is gone; the locks in the domains are the detail.
- With no certificate at all the same rule applies: every name gets the open lock, so the card never
  looks fine when it is not.

The confusing case in the screenshot — `captcha.planckly.com` pointing at `api2.planckly.com-0001` —
was real and is now unmistakable: the certificate is there, it is shared, and its SANs do not include
`captcha.planckly.com`, so browsers would warn on it. The card now says so three ways: the open lock
on the name, the `doesn't cover this block` tag on the certificate, and the Expand button (disabled,
because the certificate is shared).

Evidence: a viewmodel test for `not_covered` (including the no-certificate case, where every name is
uncovered), the smoke asserts the shield and that the Configuration card and the old wording are gone,
and the browser walkthrough asserts the open lock on chat2's name, the shield on promocue's, the new
tag, and the absence of both removed pieces. 333 tests, `ruff` clean, smoke green, walkthrough green.

## The attention list, and the layout bug under it (2026-12-04)

- **File contents is a section of its own again.** The card rewrite had left a duplicate
  `<div class="cards">`, so everything after the blocks — the extract dialogs and the file view —
  became grid items and the file view was squeezed into the card column. Removed; the file view is a
  full-width panel below the blocks.
- **The top table is now "Domains needing attention"**, built from the *same* per-block facts the
  cards use: a row appears when its block's certificate does not cover the name (including a block
  with no certificate, or a certificate file that is missing), or when the certificate expires within
  30 days. Sorted uncovered first, then nearest expiry; healthy names are not repeated here at all.
  When nothing needs attention it says so in one line.
- That also fixes the inconsistency the page had: the old table asked "does *some* lineage cover this
  name", so `chat2.planckly.com` looked fine there (a `chat2` lineage existed) while its block — which
  uses `api2.planckly.com-0001` — showed it as uncovered. One rule now, and the row carries the same
  verdict as the card.
- An uncovered name in a *shared* certificate has no Issue button in the table either: the block card
  explains why expanding it is not the tool's call.

Two test-fragility fixes fell out of running it: the walkthrough now polls the run page for "finished"
instead of racing the auto-redirect, retries opening a site page until the other host's snapshot has
seen the new file, and uses first-match locators where a block name legitimately appears twice.

Evidence: a unit test pins the attention list's selection and order; the smoke asserts the empty state
on the dev file and that a covered name leaves the table; the walkthrough asserts chat2 and captcha
are listed while api2 and promocue are not, that File contents is not inside the cards grid, and the
existing lift/extract/expand story. 336 tests, `ruff` clean, smoke green, walkthrough green (26 s).

## "I already lifted it" — and nothing on the page to check it with (2026-12-05)

The report was a dry run stopped on *Move the block into its own file* with `shared_definition`,
"there is no done button", and "I already lifted the config". Three separate facts, one shape:

- **The lift was real but had been wiped.** The two-host rig had been rebuilt since (`down -v`), so
  `planckly` was byte-for-byte the production file again and `conf.d/` was empty. Nothing in the
  console recorded the lift, and the Shared directives panel *disappeared* when the site file stopped
  defining the directives — so the one moment the page should have said "not lifted any more" was the
  moment it went silent. The panel is now always on: per host, the path of
  `conf.d/nginx-console-shared.conf`, whether it exists, what it defines, which blocks of this file
  use each directive, and the file's own text inside a `<details>` (the inventory now ships the
  file). A file that exists but is not included by `nginx.conf` is called out — that is the case
  where "lifted" and "loaded" differ.
- **A failure the card already knew about was only discovered at apply time.** The block card now
  says **needs lift** when the block uses a directive its file defines at the top, and the move
  dialog explains it with the move button disabled; the helper still refuses (`shared_definition`)
  because the console is not the only caller. `shared_uses` is reported per block by the helper, and
  the viewmodel turns `uses ∩ still-defined-in-the-file` into that flag — the union across hosts, so
  a host that has not been lifted keeps the block blocked.
- **"Press Done" pointed at a button that did not exist for this kind of step.** Done belonged to
  the operator's own DNS step; a failed automatic step had no control at all. The host card now
  carries Done whenever the chain stopped on a step the helper runs — it re-arms the same group
  through `/changes/{group}/recheck`, which is what the sentence always promised — plus the
  helper's sentence for the reason (not a log tail) and a link to the lift dialog when the code is
  `shared_definition`. The timeline's "current" step now includes the failed one, so the details are
  open on load instead of behind a click. Done is *not* offered while a step already has an action of
  its own: an unregistered name is fixed by the step's Register button, and a second Done beside it
  would only re-run the same failing check (the smoke asserted exactly that and caught it).

One performance bug fell out of this: the first `shared_uses` implementation rebuilt "everything
outside this block" per block, which is quadratic in the file — a 1 MB, 2000-block vhost fixture took
the inventory test from 1.4 s to a hang. It now reads the file's http-level names once per site.

Evidence: helper tests pin the inventory's `shared_file` before/after a lift and the per-block
`shared_uses`; `tests/app/test_shared_view.py` pins the panel's three states (nothing lifted, lifted
with the file text and "used by", lifted but not included) and the failed-run page's Done/reason/fix;
the JS harness opens the failed step; the smoke and the two-host walkthrough assert the panel before
and after the lift. The whole suite, `ruff`, the JS harness, the smoke and the two-host walkthrough
are green.

## Review fixes 1: issue-cert, wildcards, job endpoints (2026-12-05)

The first batch of `REVIEW-2026-12-05.md`, in its severity order.

- **`issue-cert` no longer re-renders the block.** It repoints the two `ssl_certificate` lines and
  updates `# cert-name:` when the lineage moves; locations, `if` blocks, headers and block 0's
  http-level `map`/`log_format` survive. It refuses to expand a lineage another block also uses
  (`cert_not_owned`, the button is gone from the cards) and a block with no certificate line
  (`no_certificate`). `_retarget_cert` matches to the first `;`, so a path with a space works.
- **`covers()` was inverted for wildcards**: `*.a.com` covers `x.a.com` and not `x.y.a.com`.
- **The job stream and cancel were broken by `request.app.state`** where the function wanted the
  app. Both fixed; the stream now also notices when the stored 64 KB tail rolls over and sends a
  `reset` the page replaces itself from (previously it stopped updating).
- **A registration's adopt result no longer drives the run timeline** (it is a list of name rows,
  and produced the 500 after Register). Malformed ids on `/jobs/…` and `/changes/…` are 404, not a
  database error.
- Tests: `tests/app/test_http_jobs.py` is the first HTTP-level suite (real ASGI app, fake pool) and
  covers the stream, the reset, cancel, the 404s and the adopt row; helper tests pin the splice and
  the ownership refusals.
## Review fixes 2: Origin on every POST, step-up lockout, invite enrolment (2026-12-05)

- **Origin is enforced in the middleware for every non-GET**, not only on `/login` and `/invite`
  (REVIEW 3.1). A missing or other-site `Origin` is a 403 page and an audited refusal; the two
  per-route checks are gone, so a new POST cannot forget it.
- **A wrong step-up code is audited and counts toward the lockout**, with the same exponential
  backoff a wrong password gets; a locked account is refused before the code is even checked (3.3).
- **An invite is consumed only when the first code is confirmed** (3.2). Setting the password stores
  it and the TOTP secret but keeps `invite_hash`, so reopening the link shows the same QR again;
  a wrong code keeps the invite, a right one enrols, records the step and redirects to sign in.
- **Argon2 runs in a worker thread** (`asyncio.to_thread`) in login and enrolment, so a burst of
  logins cannot stall the job loops (3.4).
- The invite QR was also broken (`segno` writes bytes into a `StringIO`); it was never exercised
  until these tests. `tests/app/test_http_security.py` now covers all of the above over HTTP.
## Review fixes 3: SIGTERM rollback, atomic chain, reload rollback, port 80, managed header (2026-12-05)

- **SIGTERM rolls back a half-applied vhost** (DESIGN §5.9): every write since the last commit is
  remembered, a signal restores it and exits 128+signal; a successful command commits. The console
  now starts the job in its own process group and signals the group, so `sudo` dying no longer
  orphans the root helper (REVIEW 1.3). The log tail is an `asyncio.Queue` fed by the reader
  threads, so a timeout no longer leaves a thread blocked in `events.get` (was §4).
- **The chain is one transaction**: `depends_on` is part of each INSERT and the whole run commits
  once, so a job is never claimable without its dependency (1.7).
- **A failed reload restores the previous vhost** and reports exit 8 (1.6).
- **Managed files listen on port 80**: `add`/`add-block` write a redirect block, and `add-names`
  keeps it in step — rewriting certbot's `if ($host = …)` chain, which could not be extended a name
  at a time (1.5). A file's TLS block and its redirect are one logical block (`logical_blocks`), so
  `add-names` no longer asks which of the two to edit.
- **`managed` means the leading header says so.** The marker was searched for anywhere, so a comment
  mentioning it made a hand-written file editable (1.8).
## Review fixes 4: documentation drift (2026-12-05)

- **DESIGN.md**: the broken `|`n|` row split into `extract-block` and `register`; the sudoers block
  and its paragraph now name the eight verbs; `sites-available/<primary>.conf` → `<primary>` plus the
  port-80 redirect block; `managed` defined from the leading header; `issue-cert` described as the
  certificate-line splice; `tests/vectors/console.json` (never existed) → the app validator tests;
  htmx removed from the stack table and §6.9's meta tag; §6.10/§6.11 moved in front of §7 and their
  run-together bullet split; §6.6 no longer claims `create_subprocess_exec`/no-`killpg`; §5.9 now
  describes the implemented SIGTERM rollback; §6.5's CSRF row says the middleware enforces it; §6.9's
  route table matches the real routes; audit actions and invariants updated (Origin is invariant 9).
- **PLAN.md** status line and the phase 0–5 boxes; htmx wording in T3.4/T4.2, `apply` endpoint in T4.3.
- **TESTING.md** and `dev/hosts/README.md`: "six" sudo commands → eight.
## Review fixes 5: the ops and security tail (2026-12-05)

- **The console comes up when Postgres does not** (DESIGN §6.4): startup logs the failure, serves a
  login page that says the database is unreachable, and starts no job loops. Origin refusals are not
  audited while the database is down (they could not be).
- **The sidebar no longer runs the whole view model**: `viewmodel.nav` reads only site keys and the
  count, and the middleware calls it for authenticated GETs only — not for POSTs or the SSE poll,
  which used to load every snapshot's raw file.
- **Inventory reads each lineage once**: SANs are cached per run and the Context is built once per
  call, instead of `openssl` twice per lineage plus once per block (REVIEW §4). The dig check now
  retries a cached miss against 1.1.1.1 and says which resolver answered.
- **Config**: the drift hash ignores `base_url`/`listen` (each host's own address), and the version
  comes from the bundle's `VERSION` file (`bundle.sh` writes the git sha), so drift can fire.
- **Security tail**: the invite link is flashed in a two-minute cookie instead of `?invite=`; role
  change exists (`POST /users/{id}/role`, ending that user's sessions, with the self/last-admin
  guards); unticking every host is a 422; Register refuses a host that is not in the change and maps
  a busy helper to 409.
- **Dev loop**: `NC_DEV_PORT` / `NC_SMOKE_BASE` let the dev server and smoke use another port, which
  is also how the smoke was re-run cleanly while a stale listener held 9100.
## Review fixes 6: the UX ordering, upstream health, and editing a block (2026-12-05)

- **The site page leads with the blocks**: the attention table moved below them, and *Shared
  directives* (an internal refactoring step) is now behind an **Advanced** disclosure.
- **`_`, `localhost`, bare IPs and wildcards are not domains** any more: they were rows with an
  "Issue certificate" form nothing can issue for. A not-covered row shows `—` for expiry instead
  of a date belonging to a certificate that does not cover it. The overview card says "N
  certificates" when a site owns several, and "1 site" is singular.
- **`edit-block SITE --block B --host H --port P --max-body M`** is the day-to-day change: it
  rewrites the block's `proxy_pass` (only where it pointed at the old upstream), its
  `client_max_body_size` and the two header comments, then the usual `nginx -t`/reload with
  rollback. A dialog on every managed block card feeds it; the run has no certificate or DNS step.
- **Upstream health** is on the block card: the inventory probes each distinct upstream once per
  run and the card says `upstream down` when it did not answer from a host. Probing per block used
  the 2 s connect timeout, which made a snapshot take ~40 s and delayed every refresh — one probe
  per distinct upstream at 0.4 s fixed both the UI and the delay.
- **Smoke**: waits are deadline-based (0.2 s polls for up to 60 s, plus a wait for the first
  inventory before asserting on the overview); the 30-iteration loops silently became 6 s waits
  when the poll interval was tightened.
## Review features: disable/enable, restore, renewal visibility, recent errors (2026-12-05)

- **`disable`/`enable`** move only the `sites-enabled` entry. Disable archives a copy first (never
  deletes `sites-available`), both go through `nginx -t` and one reload, and a failure restores the
  entry. A hand-written file is refused (`not_managed`). The inventory now also lists
  `sites-available` files that are not enabled (`enabled: false`), so the site page can offer
  **Enable Site** and a `disabled` tag. Both are change requests (`disable`/`enable`) with a
  vhost → test → reload timeline.
- **`archives SITE`/`restore SITE ARCHIVE`** list and copy back a vhost's archived versions. The
  listing ships in the inventory per site; restore is a change request and reuses `apply_file`, so
  a bad candidate rolls the previous file back. The site page gains
  *Advanced → Previous versions* with a Restore dialog.
- **Renewal visibility**: `inventory` adds `renewal` (`timer_active`, `timer_next`,
  `last_log_mtime`) from systemctl and the log's mtime only; every call is optional. `/certs`
  shows it per host and flags an inactive timer.
- **Recent errors**: each site's inventory carries the `error_log` path (block, then http level,
  then `/var/log/nginx/error.log`) and the last 20 lines / 8 KB of that file; *File contents* has a
  collapsed **Recent errors** per host.
- **sudoers** gains `disable *`, `enable *` and `restore *` (twelve patterns); `archives` is
  read-only and reached through the inventory rather than a new privilege.
## Review fixes 7: the rest of the feature list, and the rig on 22.04 (2026-12-05)

- **Day-to-day management is in the browser**: `edit-block` (upstream + body), `remove-names`,
  `disable`/`enable`, `archives`/`restore`, and the inventory's error-log tail. The site page has a
  dialog for each, all through the same review → Begin → chain, with the vhost/test/reload timeline.
  A disabled site stays listed (inventory reads `sites-available` too) and carries its tag.
- **Certificates page**: the certbot timer's state/next run and the last renewal log time, per host.
- **Domains tables are one row per domain** with a ✓/✗ mark per host, instead of one row per host
  in both the overview and the site's attention table.
- **The rig is production-shaped**: Ubuntu 22.04, Python 3.10.12, the console installed from the
  real `deploy/bundle.sh` tarball and `vendor/`, and `planckly` is the hand-written file with no
  managed header. `twins.py` now walks the production path (read-only cards → lift → extract →
  register → add-names) and falls back to the console's File contents when the process cannot reach
  the Docker API. Verified green; `docker exec cat` on both hosts shows the added name, and
  `python3` is 3.10.12 with `/opt/nginx-console/vendor` present.
- `dev/check_fast.py` is ruff + `tests/app` + `tests/helper -x`, the per-change loop in one command.
## VERIFY fixes: the archive, redirect and host gaps (2026-12-05)

The second-pass verification (`VERIFY-2026-12-05.md`) found A5–A9 and a list of smaller
inconsistencies. All of them are fixed:

- **Archive ownership is exact.** A flat archive is `<reason>-<stamp>-<owner>` and the *whole*
  trailing name must equal the site's file, so `app` cannot claim `disabled-…-my-app` (A5).
- **Every write leaves an undo point.** `apply_file` saves a `pre-<stamp>-<file>` copy before it
  replaces anything, so edit-block, remove-names, issue-cert and restore are as restorable as
  add-names and disable. Archive times are the time it was archived (not the source's mtime), and
  flat archives are pruned to the newest 20 per file (A6, retention).
- **A block that keeps a shared lineage can get its own.** `issue-cert` issues a new lineage named
  after the block when the shared one is not; the card says "Give It Its Own Certificate". Only a
  lineage that is itself named after the block is still refused (A7).
- **An unexpected exception rolls the written vhost back**, so a hung `nginx -t` cannot leave an
  untested file behind (A8).
- **Register works from any console.** A click that lands on a host outside the change registers
  here, seals the credentials in the shared database and queues an adopt job for every host in the
  change (A9).
- Section B: `_` no longer appears on the site card; Move To Its Own File is hidden for a file that
  already holds one block; the review page says Update for edit/remove; a restore is named by its
  version; the global error log is labelled "(all sites)"; nav loads for POST error pages too; the
  run breadcrumb is "Overview / Preview / run"; wildcards are back in the tables and coverage uses
  the helper's `covers()` rule; a disabled site warns when another file still answers its names on
  port 80.

Evidence: `pytest -n auto` 439 passed, 1 skipped; `ruff` clean; `dev/smoke.py` green; the rig was
rebuilt and `twins.py` green, `http://<name>` → 301 on both hosts, `nginx -t` successful on both.
## VERIFY section C: the test and dev-loop claims (2026-12-05)

- **`smoke.py` is re-runnable.** Its reset step now also removes the block a previous run extracted
  (`loyalty.game.planckly.com`) as well as restoring `planckly` and removing the lifted conf.d file;
  two consecutive runs against one dev server are both green (the second in 78 s).
- **A stopped run fails at once.** `wait_for_run` watches for "was cancelled"/"stopped at the step"
  and raises with the page, instead of waiting out the 120 s deadline for a success that cannot come.
- **`twins.py` no longer hides its disk check.** When the process cannot reach the Docker API it
  fails with the instruction to run from a shell that can; `TWINS_SKIP_DOCKER_CHECK=1` is the
  explicit opt-out and prints that the console's File contents was used instead. Verified: with the
  opt-out, twins is green and a manual `docker exec` on both containers shows the added name (3
  occurrences: header, TLS block, port-80 redirect).
- **The database-down startup is tested.** `tests/app/test_startup.py` runs the real lifespan with
  `make_pool` failing and asserts `db_ready is False`, the error kept, and `/login` → 503 with the
  explanation.
## The one-site rig fixture, and a demo of the operations (2026-12-05)

- `dev/hosts/sites/planckly` is now the supplied production file: thirteen server blocks, one
  hand-written site — chat2, api2, captcha, arcane, promocue, loyalty, the `_` default server on 443
  and 80, and the five certbot port-80 redirects. The rig's fixture certificates already cover every
  lineage it references.
- `dev/hosts/demo_ops.py` walks it through the operations and prints what the page said: the
  read-only hand-written page, lift, `extract-block --keep-cert`, a refused no-op edit and a real
  edit, the refusal to remove the primary name, issuing the block its own certificate through the
  DNS step, add-names/remove-names, disable/enable, and a restore. It is green end to end.
- The tour found one real bug: `shared_with` was computed within a single site, so a block extracted
  with `--keep-cert` looked unshared and its card offered "Expand Certificate" instead of "Give It
  Its Own Certificate". It is now computed across all sites (with the owning file named), and
  `test_a_shared_lineage_is_detected_across_files` pins it.
- `twins.py`'s waiters retry a dropped keep-alive instead of aborting the walkthrough.
## Extraction now takes the port-80 redirect with the block (2026-12-05)

Moving chat2 into its own file left certbot's `listen 80` redirect behind in `planckly`: the old
file still listed the name, nginx warned about a conflicting server name on :80, and the console
rendered the leftover HTTP-only block as a card — so planckly still looked as if it had chat2.

- `extract-block` removes the port-80 redirect blocks whose names are exactly the moved ones from
  the old file, and `_ensure_http_redirect` then writes one in the new file (or leaves it to a file
  that already answers). The old file ends up with no mention of the moved names.
- HTTP-only blocks are not cards any more: the helper leaves them out of `block_list` and
  `managed_info.blocks`, and the viewmodel skips them too (for snapshots taken before this).
- Checks: `test_extract_moves_the_port_80_redirect_with_the_block`,
  `test_the_block_list_does_not_include_redirect_blocks`, and twins now asserts the old page has
  no card (and its file no mention) after extraction. Both hosts: no `conflicting server name`
  warnings, `http://chat2…` → 301, `nginx -t` OK.

## The run page: a real prereq table, and no redirect away when done (2026-12-06)

- The DNS/prereq table is a table again. It carried `class="grid"` as well as `step-table`, and
  `.grid` sets `display: grid`, so the header cells and the value cells were laid out along one
  line. The class is gone; `_timeline.html` renders a plain `step-table`, with the header row above
  the values.
- A finished run no longer navigates itself back to the site via a 2-second meta refresh. The page
  stays where it is, says "Finished on every host.", and offers a **Back to site details** button
  after the host cards. The 3-second refresh while the chain is *running* is unchanged, since that
  is what advances the timeline.
- Tests: `test_a_finished_run_waits_on_a_back_button_instead_of_redirecting` and
  `test_the_prereq_table_is_a_real_table_not_a_grid`.

## A superseded failure no longer outlives its attempt (2026-12-07)

A change group accumulates attempts: when a dry run stopped on an unregistered name, Register and
Done appended a fresh preview/apply pair. The old failed preview stayed in the group, and the card
read the reason and the Done button from *any* failed row — so a page whose newest apply had
succeeded still showed the red "names are not ready for issuance" line and a Done button, next to a
green prereq step and "Finished on every host".

- `_failure`, `_fix` and `retry` now consider only the failed rows of the **current attempt**
  (latest apply failed, or latest preview failed with its apply cancelled/queued). Older attempts
  are history, not status.
- Checks: `test_a_successful_recheck_hides_the_previous_attempts_failure`, and a live walk on the
  rig (add-names → stopped on DNS → Register → finished): red line and Done form gone, finished
  banner and Back to site details present.

## The timeline takes its steps from the apply, not whichever row sorted last (2026-12-07)

Steps 4–6 stayed numbers on a finished extraction page. The preview and apply of one chain are
inserted with the **same** `created_at`, so `ORDER BY created_at` may return either first; `_cards`
kept "the newest row that has a result" and could land on the preview. Its result has
`nginx_test`/`reload`/`probes` keys but null values, while the card's phase sentence came from the
successful apply — green ticks for 1–3, numbers for 4–6, "Finished on every host".

- `_attempts` now groups a host's jobs into attempts by `created_at` (the timestamp *is* the
  attempt; row order within a tie means nothing). `_steps_row` takes the newest attempt's apply
  when it has a result, else its preview, and falls back to an older attempt only while a fresh one
  is still queued. Failure, fix, retry, state and success all read that same attempt.
- This is the structural fix rather than another ordering guess: one place decides "what is the
  current attempt", so the timeline, the red reason, the Done button and the finished state cannot
  disagree again.
- Tests: `test_steps_come_from_the_apply_even_when_it_sorts_before_its_preview` (both row orders),
  plus the earlier recheck test. Live: the finished extract page shows `step-mark done` for test,
  reload and probe on both hosts; `twins.py` green; 447 passed, 1 skipped; ruff clean.

## The review page plans the real lineage, and does not claim an unrun check (2026-12-07)

Adding `loyalty.planckly.com` to chat2 reviewed as "Expand the lineage loyalty.planckly.com" —
because the review page is rendered before the helper's dry run and `_cert` fell back to
`request.names[0]` for the certificate name. The page also said "Every name already has a
registration and a resolving CNAME", a check it had not run.

- `_plan_for` reads the block from the inventory and hands `steps_for` the facts the review can
  know: the block's own `cert_name`, all names after the add, and (for a new block) whether a
  lineage already covers the names. The plan now says *Expand the lineage chat2.planckly.com*, with
  `--cert-name chat2.planckly.com -d chat2.planckly.com -d loyalty.planckly.com`.
- With no dry run yet, the prereq step is pending and says the dry run will check registration and
  CNAME — instead of the false "already registered". Run pages still use the helper's real result.
- Check: `test_the_review_plan_uses_the_blocks_own_lineage`; live review of the chat2 add shows the
  chat2 lineage and both names in the command. 448 passed, 1 skipped; ruff clean.

## A dev-host installer, and the database URL from the browser (2026-12-07)

- `deploy/dev-install.sh` installs a single-host development console from a checkout. It bundles no
  database: it prompts for the PostgreSQL URL (hidden), or takes `--db-url`, or `--no-db` to connect
  in the browser. It installs only `src/`, `vendor/` (pinned deps), `script/`, `migrations/`, the
  helper, sudoers, the admin wrapper and one unit — no backup timer, no legacy CLI, no tests/docs.
- `/setup` connects the database when the URL was not supplied. First run uses the token the
  installer prints (and spends it on success); later an admin can switch the database with a TOTP
  step-up. The URL is validated and migrations applied **before** it is written or the live pool is
  replaced, so a typo cannot take a working console down. The page is enabled only by the dev
  installer's `setup_allowed` marker; a production host keeps failing closed.
- `Config.load` allows an empty `database_url` only with that marker; the app starts, explains that
  no database is configured, and serves `/login` 503 until setup completes.
- Verified in a throwaway Ubuntu 22.04 container: installer with `--db-url` migrated and minted the
  first invite; `--no-db` run showed 503, `/setup` 200, POST connected and minted the invite, the
  token was spent, and `/login` was 200 without a restart. Suite 453 passed, 1 skipped; ruff clean.

## Dev installer: provision the map, and never erase a configured database (2026-12-08)

- A fresh dev host with no `$connection_upgrade` map could not add a site: the generated vhost uses
  it. `dev-install.sh` now adds `/etc/nginx/conf.d/nginx-console-upgrade.conf` when no map exists,
  tests nginx and reloads it.
- Re-running the installer with `--no-db` (or just Enter at the URL prompt) used to truncate
  `/etc/nginx-console/database_url`, losing a database configured through `/setup`. An existing URL
  is now kept; only `--db-url` replaces it (validated first). Migrations on a kept URL warn instead
  of failing the install when the database is temporarily down.
- README-dev has troubleshooting for the map error and for where "Lift" appears.

## Proxy-only sites, with the certbot HTTP-challenge command (2026-12-08)

- **+ Add Site → certificate → “Not yet — HTTP-only proxy”** creates a port-80 proxy with no
  certificate: no DNS prereqs, no certbot call, no HTTPS probe. The helper verb is
  `add … --no-cert`.
- Both the review page and the new site page show the command to run next:
  `sudo certbot --nginx --redirect --cert-name <primary> -d <name> …` (ACME HTTP challenge).
  Certbot's nginx plugin adds TLS to the managed vhost; the site page then shows the certificate.
- A no-cert proxy block is still a block card (it has an upstream); a port-80 redirect is not.
  `http_only` hides the certificate section and its Issue/Expand actions, which cannot work on a
  block with no `ssl_certificate` lines.
- Tests: helper writes an HTTP-only file and skips certbot; request round-trip carries `no_cert`;
  the plan has only vhost/test/reload; the review shows the certbot command; inventory keeps the
  proxy block but not a redirect. 458 passed, 1 skipped; ruff clean.

## Refresh inventory from the UI (2026-12-08)

A certificate obtained outside the console (certbot `--nginx`) only appeared after the next
snapshot, up to five minutes later, and there was no way to ask for one. There is now a **Refresh**
button in the top bar (all pages) and in the HTTP-only banner. It sets the refresh flag for every
configured host; each host's inventory loop picks it up within ~2 seconds. It is read-only, so it
needs no TOTP step-up.

## Hosting the console itself, without the self-managed loop (2026-12-08)

`deny_ports` includes 9100 on purpose, so Add Site refuses to proxy to the console's own port. A
console-managed vhost for the console is a bootstrap loop: a broken change to it takes the UI down
with the only tool you would use to fix it. README-dev now documents the supported route: a
hand-written vhost proxying 127.0.0.1:9100 (with SSE buffering off), certbot `--nginx`, then
`base_url` set to the public HTTPS URL and a restart.

## User admin forms ask for the TOTP code again (2026-12-08)

The Users page's role/disable/reset/invite forms all call `require_stepup`, but none had a code
input. After the 20-minute window closed, every action returned 403 with nowhere to type a code —
including the first invite right after a password-only login. The page now gets `stepped_up` and
shows a code field on each form when the window is closed (and a hint saying why). Inside the
window no field is rendered.

## User actions use one TOTP popup, with a locked look while the window is closed (2026-12-08)

The inline code fields (one per row action) were ugly and repeated. The Users page now renders the
code field once, in a native `<dialog>`. When the 20-minute window is closed every action that needs
step-up gets a quiet red tint and a "needs TOTP" tooltip; clicking it opens the popup with the action
name, copies that form's fields (role, username) into the dialog and posts to the same URL with the
code. Inside the window the buttons are normal and submit directly; no popup, no extra field.
`users-totp.js` is loaded only in the closed-window state; the dialog uses the existing
dialogs.js close/backdrop behaviour and otp.js formatting.

## Users page polish: action buttons, aligned invite form (2026-12-08)

The row actions are real buttons now (ghost buttons with icons), right-aligned in an actions cell,
with a consistent 8px gap; the role select is compact and sits beside its Set Role button. The invite
card is a three-column grid (username / role / Create Invite, aligned on the baseline) that stacks on
narrow screens. The TOTP tint is applied to the button itself, not to link text.

## Invite links are shown again until accepted (2026-12-08)

A created invite used to be displayed once and then only stored as a hash, so the admin could not
find it again after leaving the page. Migration 0003 adds `users.invite_token_enc`; the token is
sealed with the app's Fernet key at creation/reset (web, CLI and first-run setup), cleared when the
invite is confirmed, and decrypted for the Users page. Invited users get an **Invite Link** button
next to their other actions; it opens a dialog with the link, its expiry, a **Copy invite link**
button and the note that it works until accepted. The flash after creation remains, now saying the
link is also available from the button.

Old invites created before this migration have no stored token; Reset Access issues a new one.
The 24-hour expiry is unchanged and shown in the dialog.

## The dev installer stops reinstalling unchanged dependencies (2026-12-08)

`dev-install.sh` ran `pip install --target vendor` on every deploy. It now writes
`/opt/nginx-console/.vendor-requirements` holding the requirements.in hash plus the
cpython/arch id; a re-run with the same values prints "already installed" and skips pip (and the
apt check for python3-pip). A changed requirements.in or a Python/architecture change reinstalls;
`--reinstall-deps` forces it. Verified with two consecutive installs in a fresh Ubuntu 22.04
container: the first installed, the second skipped.

## Renewal: understand certbot's real mechanism, and stop false "no renew hook" flags (2026-12-08)

Two assumptions were wrong on a normal apt/cron host. The renewal panel only checked
`certbot.timer` (Debian installs renew from `/etc/cron.d/certbot`, leaving the timer inactive), and
every certificate without a `renew_hook` was flagged — but `certbot --nginx` renews and reloads
itself, so only certbot's **manual** authenticator (the console's ACME DNS certificates) needs one.

- Inventory now reports each lineage's `authenticator` and `installer` from its renewal conf, plus
  the renewal mechanism: `certbot.timer`, `snap.certbot.renew.timer`, `certbot-renew.timer`, or
  `cron` (scanning `/etc/crontab`, `cron.d`, `cron.daily/weekly/monthly`). The panel shows the
  mechanism instead of a hard-coded timer name, and only warns when nothing is active.
- `cert_flags` adds `no renew hook` only for `authenticator = manual`; nginx-plugin certificates are
  clean. `orphan` is no longer amber (it is informational; only expired/expiring/manual-hook are).
- Tests: cron detection with an inactive timer, authenticator parsing, nginx vs manual flags, and
  the renewed panel text. 464 passed, 1 skipped; ruff clean.

## Extract dialog: do not offer "keep the shared certificate" when nothing is shared (2026-12-08)

Extracting a block whose certificate is already its own and named after the new file (fixtainer) is
a **reuse**: the helper moves the lineage with the block and calls no certbot. The dialog still
printed the shared-certificate paragraph and the "Keep the shared certificate instead" checkbox.
It now says plainly that no new certificate is issued and hides the checkbox in that case; the
checkbox remains only when the certificate is shared or named differently from the new file, where
it actually matters.

## Extract review: reuse means the DNS and certificate steps are skipped (2026-12-08)

The extract dialog knew a block could reuse its lineage, but the confirm page had no plan for
`extract-block`: it always drew "Add the DNS record" plus "Issue the lineage …". The plan now comes
from the inventory (own lineage named after the new file, or keep/issue), and the timeline renders
those two steps as skipped when the certificate simply moves with the block. The same applies on
the run page once the result is in.

## Add Names can skip ACME DNS and hand over the HTTP-challenge command (2026-12-08)

The Add Names dialog now has an opt-out: "Add the names only — no ACME DNS certificate now". The
helper's `add-names --no-cert` edits only `server_name` and the header, skips registration,
prereqs and certbot, and deliberately leaves the existing port-80 redirect block alone (a
server-level redirect would get in the nginx authenticator's way). Both the review page and the
site page show:

    sudo certbot certonly --nginx --expand --cert-name <lineage> -d <all names> \
      --deploy-hook 'systemctl reload nginx'

`certonly` performs only the HTTP challenge; the vhost already points at the lineage, and the
deploy hook reloads nginx. The site page shows it under "Names not covered by …" until the console
sees the expanded certificate. 469 passed, 1 skipped; ruff clean.

## bundle.sh works for a non-root builder (2026-12-10)

`deploy/bundle.sh` defaulted its output to `/root/work/nginx-console/releases` even when run as a
normal user, so a dev-box build died with "cannot create directory '/root'". It now defaults to
`$HOME/nginx-console-releases` unless root, still accepts `OUT_DIR=...`, and resolves `REPO` before
using it in the default `VERSION` (which was an unbound-variable failure under `set -u` when
`VERSION` was not set).

## bundle.sh default output is \$HOME/work/nginx-console/releases (2026-12-10)

The default now matches the production install path (`/root/work/nginx-console/releases` for root,
`$HOME/work/nginx-console/releases` for a normal user) and is created on demand. The earlier
`$HOME/nginx-console-releases` fallback is gone; `OUT_DIR=` still overrides.

## The console installs its own acme-dns hook (2026-12-10)

The console still depended on a hook set up outside it. `/usr/local/bin/acme-dns-hook` came from the
TLS runbook, and a fresh host had neither the hook nor `registrations.json`, so "install the console"
was really a two-part job — which the owner hit when deploying to the live hosts.

- `script/acme_dns_hook.py` is now part of the release: the same contract as the runbook hook
  (`CERTBOT_DOMAIN`/`CERTBOT_VALIDATION`, POST to acme-dns, then poll the authoritative nameserver
  until the token is visible), stdlib only, with the flock and the 43-character token check. It adds
  optional endpoint overrides in `/etc/letsencrypt/acme-dns/hook.json`, so a private acme-dns
  instance is configured without editing an installed file.
- `install.sh` and `dev-install.sh` install it at `/usr/local/bin/acme-dns-hook` — the path every
  renewal conf records, so lineages created before the console keep renewing. A differing hook is
  copied aside first as `<path>.bak-<timestamp>`. The installer creates an empty
  `registrations.json` (0600, directory 0700) only when the file is absent and never touches an
  existing one.
- The helper's dry run now refuses to plan a certificate when the hook is missing or not
  executable: exit 3 `hook_missing`, naming the path and `deploy/install.sh`. The run timeline marks
  the certificate step, not the DNS one, because the DNS check already passed. Before this the first
  sign of a missing hook was certbot's own error during the real run.
- The two-host rig installs the bundled hook instead of a do-nothing stub, and the devserver points
  `NAP_ACME_HOOK` at the same file, so neither path can pass without it.

Tests: twelve hook tests against a local acme-dns stand-in and a `dig` stub (publish and verify,
short token, unknown and incomplete registration, HTTP refusal, unexpected answer, invisible token,
missing dig, `hook.json`, environment precedence); a helper test for `hook_missing`; the install,
packaging and README path tests extended. 488 passed, 1 skipped; ruff clean. The two-host rig was
rebuilt from the release and its walkthrough passed every functional step (its final disk check
needs the Docker API, which the sandboxed process cannot reach; the files were compared with
`docker exec` instead).

## A DNS lookup timeout no longer hides the CNAME to create (2026-12-20)

Adding `haymo.planckly.com` in production registered the name, then the next dry run stopped with
`TimeoutExpired: Command ['dig', '+short', 'CNAME', ..., '@1.1.1.1'] timed out after 10 seconds`.
No CNAME target and no Register button appeared; instead the "Add the DNS record" step showed a
green tick and "Every name already has a registration and a resolving CNAME."

- **Cause:** `cname_target` called `dig` with default retries (5s × 3) under a 10s
  `subprocess.run` timeout, and no handler for `TimeoutExpired`. A public resolver that dropped
  packets therefore crashed the check before it returned any row. The catch-all emitted only
  `{ok: false, error}`; `_prereqs` treated the empty `prereqs` list as success, and the target
  that the registration already knew was never drawn. It also told the operator to create a record
  that had already been made.
- **Helper:** each `dig` now has `+time=2 +tries=1` and a 5s subprocess cap, and a timeout, a
  failed `dig` or an `OSError` is recorded per resolver instead of raised. `check_prereqs` still
  emits the name's `cname_target`; rows carry `cname_check` (`ok`, `missing`, `mismatch`,
  `unavailable`, `not_checked`) and a diagnostic `detail`. A local timeout can still fall back
  to 1.1.1.1, and a successful fallback after a local timeout says so.
- **Timeline:** a failed result with no `prereqs` rows is now `failed — unverified`, never
  `done`, when the change needs a certificate/DNS check. A change that reuses a certificate is
  still `done`, so a later certbot failure is not mislabelled a DNS failure. The table shows
  "DNS check unavailable" and, crucially, still shows the CNAME row and its Done button.
- **Runbook:** §4.1 shows how to recover a CNAME that was never displayed: read only the
  `fulldomain` from `registrations.json` on each host, create the record, verify from each host,
  then press Done. It warns not to click Register again and that the check needs a resolving host.
- **The record itself:** the follow-up showed the intended owner was NXDOMAIN in public DNS while
  the record existed at `_acme-challenge.haymo.planckly.com.planckly.com`, and 1.1.1.1 was
  unreachable from the host. The console's record note and §4.1 now warn that one.com's host field
  is relative to the zone: entering the full name there doubles it. The timeout fix remains
  necessary — a wrong record must still leave the target visible and the step truthful.
- **Tests:** `test_a_dns_timeout_keeps_the_cname_target_to_create`,
  `test_a_timeout_from_the_local_resolver_can_fall_back_to_the_public_one`,
  `test_each_dig_call_has_its_own_deadline`,
  `test_a_failed_check_without_prereq_rows_is_not_reported_as_done`,
  `test_a_dns_lookup_that_could_not_run_still_shows_the_record_and_done`, and
  `test_a_failed_run_after_a_reused_certificate_does_not_mark_dns_failed`. 494 passed, 1 skipped;
  ruff clean.

## Done re-added api01, so api02 never got the site (2026-12-22)

Adding `influencer-voucher.planckly.com` to api01 and api02: api01 was registered, its CNAME was
created, its dry run passed and its real run created the certificate and site. api02 had the
shared registration copied to it, but its dry run reported "no DNS entry found" (its own resolver
had not caught up). Pressing **Done** re-armed the whole chain: api01's fresh dry run now failed
`site_exists — use add-names to extend it`, api02 never ran, and the site page said "on api01".

Three defects combined; fixing only one would leave the trap open.

- **The run applied host one before checking host two.** `enqueue_run` chained
  `preview(h1) → apply(h1) → preview(h2) → apply(h2)`, so a CNAME visible to api01 but not yet to
  api02 let api01 change first. It now chains **all** previews in host order, then the applies in
  host order after every preview. A failure in any dry run cancels every real run.
- **Done re-ran hosts already applied.** `change_recheck` took the hosts from the group and
  re-armed all of them; `add` is not idempotent and refuses an existing site. New
  `_pending_hosts` excludes hosts with a succeeded `apply`; both recheck and register use it, and
  registration/adopt jobs go only to unfinished hosts. With every host applied, Done redirects
  without enqueueing anything.
- **The page kept showing the retry's self-inflicted failure.** `_cards` now displays the newest
  attempt whose real run succeeded and ignores later attempts on that host; an applied host stays
  finished and offers no Done. The adopt message now says there is nothing to register and points
  at the CNAME check. Simultaneously, `site_exists` is a `vhost` failure, not a DNS one, and a
  dry run that stopped before the DNS check shows the DNS step as pending rather than
  `failed — unverified`.
- **Runbook:** §2 and §3 state the two-phase order and that Done resumes only unfinished hosts;
  §4.2 covers the partial-host state, including the immediate recovery before this release (add
  the site on api02 only) and the post-release Done behaviour.
- **Tests:** `test_every_host_is_checked_before_any_host_is_changed`,
  `test_done_resumes_only_a_host_that_has_not_applied`,
  `test_done_with_every_host_applied_does_not_start_another_run`,
  `test_pending_hosts_keep_configured_order_and_skip_applied_ones`,
  `test_unregistered_names_ignore_finished_hosts_old_failures`,
  `test_an_applied_host_stays_finished_when_a_later_retry_fails`, and
  `test_an_existing_site_conflict_is_a_vhost_failure_not_a_dns_failure`. 500 passed, 1 skipped;
  ruff clean.

## DNS is one shared step, checked once, not once per host (2026-12-22)

The follow-up was right: a registration and its CNAME belong to the **name**, not to api01 or
api02. Even with all-preview-first ordering, the old timeline still put an "Add the DNS record"
step inside each host card and the helper repeated the CNAME lookup on every host — so a stale
resolver cache on api02 could still turn the single shared record into a second DNS failure.

- **The helper:** `add`, `add-names`, `add-block`, `issue-cert` and `extract-block` accept an
  internal `--dns-checked`. It skips only the CNAME lookup: the host still checks its own
  `registrations.json` and auth hook. A host with missing credentials still fails, so adoption
  failures cannot reach certbot.
- **The chain:** the first pending host in each run has the normal request and performs the one
  real CNAME lookup. Every later host's preview and apply carry the console-internal
  `dns_checked` job option; `ChangeRequest.as_args` stores it, `helper_argv` adds the flag, and
  every stored request reconstructed for UI actions strips it. The first host can never inherit
  the flag, even if a caller passes a stale one.
- **The page:** the run and review timelines fold every host's prerequisite into one **DNS
  setup** card above the host cards — one table, one record per name, one Copy, one Register or
  Done. The host cards then show only certificate, vhost, test, reload and probe. The card
  disappears once all hosts are done, and Register/Done still route to the existing group actions.
- **The credentials still travel:** the group's Register button adopts/registers once and queues
  an `adopt` job for every unfinished host, as before. Only the public CNAME check is shared.
- **Runbook/design:** §2 and §3 now describe the shared DNS card and the once-only lookup; the
  design records the per-host `--dns-checked` contract.
- **Tests:** `test_a_host_trusting_the_shared_cname_check_does_not_dig`,
  `test_a_later_host_reuses_the_shared_cname_check`,
  `test_the_shared_dns_flag_round_trips_before_dry_run`,
  `test_the_first_host_always_performs_the_shared_check`,
  `test_the_shared_dns_step_has_one_record_for_every_host`,
  `test_the_shared_dns_step_registers_a_name_once`,
  `test_the_shared_dns_step_disappears_when_a_name_is_ready`,
  `test_the_run_page_shows_the_dns_setup_once_not_per_host` and
  `test_the_review_page_shows_one_dns_setup_for_both_hosts`. 509 passed, 1 skipped; ruff clean.
