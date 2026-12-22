# nginx-console — design

Status: design, ready to implement · 2026-12-03 · **replaces** the earlier `DESIGN.md` and `PLAN.md`.
Companion: `PLAN.md` (ordered tasks). This file defines *what* is built; `PLAN.md` defines *order*
and never restates decisions. If they disagree, this file wins.

A small admin web UI for the two planckly API hosts (`api01`, `api02`). It shows the
certificates and vhosts of each host's nginx, and runs `nginx-add-proxy` from the browser
to publish a container behind **one or more** hostnames, with a password to sign in, a TOTP code to
change anything, and two roles.

---

## 1. Goals and non-goals

Goals
- See, per host: nginx status, every certificate lineage (SANs, expiry, used-by, flags), every vhost.
- Add a proxy site: **one or more server names → one upstream**, one certificate covering all names.
- **Add more names later** to an existing site, expanding the certificate that covers that server block.
- Operate both hosts from one login, whichever host the load balancer happened to pick.
- Small footprint: Python only, no Node/npm/nvm, no ORM, no JS build.

Non-goals (v1)
- No free-text config editor. The only mutation is a validated template render by the helper.
- No certificate upload/delete/manual issue; no ACME registration from the UI (`prepare` stays a CLI
  step, see §10). **Destructive changes stay on the CLI**: removing a name, deleting a site, deleting a
  certificate — the browser only ever adds. `nginx-add-proxy-legacy` remains the way to undo.
- No metrics dashboards, no per-IP controls (the L4 load balancer hides client IPs).
- **No health or readiness endpoints.** The static `location = /healthz` that already exists in both
  vhosts stays exactly as it is; the console adds nothing for the load balancer or for monitoring.
  Container monitoring is handled elsewhere, and this service is not a container.

## 2. Decisions (changes from the previous docs)

| Area | Decision | Replaces |
|---|---|---|
| Language | **Python 3.10+** (system `python3`; Ubuntu 22.04 ships 3.10) | Node 20 + nvm + Fastify |
| Web | FastAPI + uvicorn, server-rendered Jinja2, plain per-widget scripts, native `EventSource` for logs | React + Vite, htmx |
| DB access | psycopg 3 + plain SQL migrations (~40-line runner) | Prisma |
| Dependencies on hosts | pre-built wheels vendored into `/opt/nginx-console/vendor`; no pip, venv or compiler on hosts | `/home/nginxadmin/.nvm` (~150 MB) |
| Helper | `nginx-add-proxy` ported to **one stdlib-only Python file**; adds multi-name, `add-names`, `inventory`, `--json` | bash script |
| Reads | via helper `inventory --json` (root, sudo) | `setfacl` on `/etc/nginx` and `/etc/letsencrypt` (also exposed `privkey*.pem`) |
| Sudoers | one binary, thirteen fixed patterns | three binaries |
| Reload button | removed; `add`/`add-names` already test and reload with rollback | `POST /api/nginx/reload` |
| Roles | `operator`, `admin` (no `viewer`) | viewer / operator / admin |
| Health endpoints | none; the static `/healthz` in both vhosts is never touched | a DB-status `/healthz` route and an "add liveness to monitoring" task |
| Root-only files | bundles, admin CLI, backup job and archives under `/root/work/nginx-console` | files spread across `/usr/local/sbin` and `/opt` |
| Backups | a dedicated `nginx-console-backup` timer on **each** host, archives in `/root/work/nginx-console/backups` | widening the existing `nginx-ui-backup` pull job |
| Step-up | TOTP for state-changing actions, cached in a **20-minute** session window | a code on every POST |
| Login | username + password only; TOTP is for changes, not for signing in | password + TOTP at login |
| Names | `<label>.planckly.com` only, via `allowed_suffixes` | any valid DNS name |
| Upstreams | `localhost`, `192.168.1.5`, `192.168.1.4` — LAN addresses, never docker bridges | `127.0.0.1` + `172.17.0.1` |
| Source control | new git repo inside `nginx-console/` | loose files in the working folder |
| Bootstrap, reset | invite links (CLI or admin UI) | `/setup?token`, recovery codes |
| Snapshots dir | dropped; helper already archives rollbacks | `/var/lib/nginx-console/snapshots` |
| Two hosts | **DB job queue with a target host**; each host publishes its inventory to the DB | "shared DB makes both hosts identical" (false for certs/sites) |
| systemd sandbox | `PrivateTmp`, `MemoryMax` only | `ProtectSystem=strict`, `ReadOnlyPaths`, `ProtectHome` (these also bind the sudo'd root child and would break the helper) |

Unchanged: Postgres at `192.168.2.3:5433` (db `nginx_console`, role `nginx_console`, `sslmode=require`);
exposure by repointing the existing `nginx.planckly.com` vhost; certificates are monitored read-only;
`nginx-add-proxy` is the only writer of nginx config and certificates.

## 3. Architecture

```
browser ─443─▶ LB (L4 passthrough, round-robin, no client IP)
                 ├─▶ api01 nginx ─proxy_pass 127.0.0.1:9100─▶ nginx-console (nginxadmin)
                 └─▶ api02 nginx ─proxy_pass 127.0.0.1:9100─▶ nginx-console (nginxadmin)
                                                     │
        both instances ──────────────▶ Postgres 192.168.2.3:5433 (users, sessions, jobs, snapshots, audit)

each instance, for ITS OWN host only:
   sudo -n /usr/local/sbin/nginx-add-proxy {add, add-names, inventory --json, test --json}
```

**Why a queue.** The LB sends a click to either host, but certificates, vhosts and `nginx -t`
are host-local, and a new name must be applied on *both* hosts, one after the other (both hosts
share one acme-dns TXT record per name, so never run issuance concurrently). So:

- Every helper run is a row in `jobs` with a target `host`. An instance executes only jobs where
  `host = HOST_ID`. A site change first chains a `preview` job for every selected host in configured
  host order, then chains the `apply` jobs in that same order after **all** previews; if one fails
  the jobs after it are `cancelled`. No host is written until every selected host's dry run passes.
  The CNAME is DNS shared by the names, so only the **first** host in the chain performs that lookup;
  the later hosts are invoked with `--dns-checked` and still check their local acme-dns credentials
  and hook, but do not repeat `dig`.
- Each instance runs `inventory --json` every 5 min, after every job, and on request, and stores
  the result in `host_snapshots`. Any instance therefore renders **both** hosts. The snapshot row
  doubles as a heartbeat (`taken_at`, `app_version`, `config_hash`).
- No peer-to-peer API, no SSH, no shared tokens.

If a host's console is down its jobs wait in `queued`; the UI shows "last seen N min ago" and the
operator can untick that host or cancel the job.

## 4. Privilege model

Service user `nginxadmin`: `useradd -r -U -M -s /usr/sbin/nologin nginxadmin` (no home, no runtime tree).
`-U` is explicit so that `Group=nginxadmin` and the `0640 root:nginxadmin` config file do not depend on
`USERGROUPS_ENAB` being set in `/etc/login.defs`. It has **no** filesystem access to `/etc/nginx` or
`/etc/letsencrypt` (no ACLs), and cannot traverse `/root` (0700), which is why nothing the service reads
at runtime lives under `/root/work`. Everything privileged goes through the helper.

```
# /etc/sudoers.d/nginx-console   (0440 root:root; check with visudo -cf)
Cmnd_Alias NGINX_CONSOLE = \
    /usr/local/sbin/nginx-add-proxy add *, \
    /usr/local/sbin/nginx-add-proxy add-block *, \
    /usr/local/sbin/nginx-add-proxy add-names *, \
    /usr/local/sbin/nginx-add-proxy issue-cert *, \
    /usr/local/sbin/nginx-add-proxy extract-block *, \
    /usr/local/sbin/nginx-add-proxy lift-shared *, \
    /usr/local/sbin/nginx-add-proxy register *, \
    /usr/local/sbin/nginx-add-proxy disable *, \
    /usr/local/sbin/nginx-add-proxy enable *, \
    /usr/local/sbin/nginx-add-proxy restore *, \
    /usr/local/sbin/nginx-add-proxy inventory --json
nginxadmin ALL=(root) NOPASSWD: NGINX_CONSOLE
```

`prepare` and `remove` are intentionally not reachable from the console. `test` is not reachable
either: `inventory --json` already reports `nginx.test_ok`, so the console never needs a bare `nginx -t`.
`prepare` is the legacy bash script (the helper `execv`s it), so granting it would hand the service
account that whole script; the console gets `register` instead — a native verb with a JSON contract
that writes only `registrations.json`, which is what makes adding a domain a browser action without
widening what the account can do.

systemd unit (comments on their own lines; systemd does not allow trailing comments):

```ini
[Unit]
Description=nginx-console
After=network-online.target nginx.service
Wants=network-online.target
# LoadCredential makes a missing secret.key a hard start failure; without a limit that is a
# permanent 3-second restart loop instead of a visible failed unit.
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
Type=simple
User=nginxadmin
Group=nginxadmin
WorkingDirectory=/opt/nginx-console
Environment=PYTHONPATH=/opt/nginx-console/vendor:/opt/nginx-console/src
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=NGINX_CONSOLE_CONFIG=/etc/nginx-console/config.json
LoadCredential=secret.key:/etc/nginx-console/secret.key
LoadCredential=database_url:/etc/nginx-console/database_url
ExecStart=/usr/bin/python3 -m nginx_console serve
Restart=on-failure
RestartSec=3
PrivateTmp=yes
# The limit covers the whole cgroup, including the sudo'd helper and the certbot run it starts
# (~150 MB peak) on top of the app's own ~100 MB. 256M would OOM-kill an issuance mid-apply and
# surface as a failed job. Raise only after measuring a real add-names run.
MemoryMax=512M
# Do NOT add ProtectSystem, ProtectHome, ReadOnlyPaths, RestrictAddressFamilies, or NoNewPrivileges.
# The sudo'd root child inherits this sandbox: it must write /etc/nginx, /etc/letsencrypt and
# /root/nginx-add-proxy, run certbot over the network, and sudo needs setuid. Add a directive only
# after a full `add` and `add-names` run passes with it.

[Install]
WantedBy=multi-user.target
```

`LoadCredential` (systemd ≥ 247; verify `systemctl --version`) hands the root-only files to the
service without making them readable by `nginxadmin` elsewhere. Read them from `$CREDENTIALS_DIRECTORY`.
**`secret.key` must be identical on both hosts** (both decrypt the same TOTP secrets in the shared DB).

Files:

```
/opt/nginx-console/{src,vendor,static,templates,migrations}   root:root 0755  the running tree
/usr/local/sbin/nginx-add-proxy            root:root 0755   the helper (Python)
/usr/local/sbin/nginx-add-proxy-legacy     root:root 0755   old bash script; prepare/remove only
/etc/nginx-console/config.json             root:nginxadmin 0640   non-secret
/etc/nginx-console/secret.key              root:root 0600   Fernet key, same on both hosts
/etc/nginx-console/database_url            root:root 0600   postgresql://…?sslmode=require (never in the repo)
/etc/sudoers.d/nginx-console               root:root 0440
/etc/systemd/system/nginx-console.service                  root:root 0644
/etc/systemd/system/nginx-console-backup.{service,timer}   root:root 0644

# everything root-only, one directory per host, next to the other apps in /root/work
/root/work/nginx-console/README.md         root:root 0644   the map: what lives where, and how to redeploy
/root/work/nginx-console/releases/         root:root 0700   bundle tarballs + SHA256SUMS + NOTES.md
/root/work/nginx-console/bin/nginx-console-admin  root:root 0700   admin/migrate CLI, root only
/root/work/nginx-console/backup.sh         root:root 0700   the backup job
/root/work/nginx-console/backups/          root:root 0700   <host>-<date>.tar.gz, 0600, 30 kept
```

`README.md` is written by `install.sh` from `deploy/README-host.md`, so it cannot drift from the
installer; it lists every path above plus the unit names, the port, the log command, the database
endpoint (never the password) and the redeploy/rollback sequence. Anyone landing in
`/root/work/nginx-console` — including a future you who has forgotten this design — starts there.

**Why the split.** `/root` is `0700` on both hosts (verified), so `nginxadmin` cannot traverse it.
Anything the service reads at runtime therefore stays outside: the code tree in `/opt/nginx-console`
and `config.json` in `/etc/nginx-console`. The unit file and the sudoers file stay in `/etc` because
systemd and sudo only read their own directories, and a symlink into `/root` would leave the service
unstartable if that tree were ever restored, moved or deleted. `secret.key` and `database_url` are read
by systemd as root through `LoadCredential` and could technically move (or be passed as credentials),
but splitting three files across two directories buys nothing. Everything *root-only and not read by the
service* — release bundles, the admin CLI, the backup job and its archives — lives under
`/root/work/nginx-console`, following the existing `/root/work/<app>` convention on these hosts.

`nginx-add-proxy` stays in `/usr/local/sbin` even though it is root-only: its path is pinned in sudoers
and in `ADD-PROXY.md`, and a human runs it from a shell, so moving it under `/root/work` would turn every
use into `sudo /root/work/nginx-console/bin/…`. For the same reason its rollback archive stays at
`/root/nginx-add-proxy/`: that is the existing bash script's documented path and one of the parity points
in T1.4, so it is not worth moving.

## 5. Helper contract: `nginx-add-proxy`

The helper is the privileged seam, so it is the most carefully specified part.

### 5.1 Form and compatibility

- One file, **stdlib only**, `#!/usr/bin/python3 -I`, Python 3.10-compatible, root-owned. External
  programs it may call: `certbot`, `nginx`, `systemctl`, `openssl`, `curl`, `dig` (if present).
- Certbot's DNS-01 auth hook ships with the console as `script/acme_dns_hook.py` (stdlib only) and
  `deploy/install.sh` installs it at `/usr/local/bin/acme-dns-hook` — the path every renewal conf
  records, so lineages created before the console keep renewing. Endpoint overrides for a private
  acme-dns instance live in `/etc/letsencrypt/acme-dns/hook.json`, never in the installed file.
- The old bash script is installed as `nginx-add-proxy-legacy`. The new helper forwards `prepare` and
  `remove` to it with `os.execv`, so the human CLI is unchanged. Port those two later if wanted.
- Requires reading the existing bash script and `ADD-PROXY.md` first. Existing behaviour that must be
  preserved: marker header, `nginx -t` gate with archive-and-rollback to `/root/nginx-add-proxy/`,
  certbot with the acme-dns hook and `systemctl reload nginx` renew hook, SAN-based reuse, reload
  (never restart), loopback probe, `--dry-run` makes no certbot call.

### 5.2 Commands

| Command | Notes |
|---|---|
| `add NAME PORT [--alias NAME]... [--host ADDR] [--max-body SIZE] [--no-cert] [--dry-run] [--json]` | `NAME` is the primary. `--alias` repeatable. Backwards compatible with `add DOMAIN PORT`. `--no-cert` writes an HTTP-only proxy (port 80) and issues nothing: the console shows the `certbot --nginx` HTTP-challenge command to run afterwards. |
| `add-block SITE NAME PORT [--alias NAME]... [--host ADDR] [--max-body SIZE] [--dry-run] [--json]` | Another server block **inside an existing managed file**, with its own certificate lineage. Existing blocks keep their exact text. |
| `add-names SITE [--block BLOCK] NAME [NAME]... [--dry-run] [--json]` | Adds names to one block and expands **that block's** certificate. `--block` is required once a file holds more than one block. |
| `remove-names SITE [--block BLOCK] NAME [NAME]... [--dry-run] [--json]` | The reverse: rewrites that block's `server_name` and its port-80 redirect, and leaves the certificate alone (its SANs may keep the names). Refuses the block's primary name and the last remaining name. |
| `edit-block SITE --block BLOCK --host HOST --port PORT --max-body SIZE [--dry-run] [--json]` | Change where one block proxies and its body size. Rewrites only `proxy_pass` (where it pointed at the old upstream), `client_max_body_size` and the two header comments. |
| `issue-cert SITE --block BLOCK [--dry-run] [--json]` | Issue the certificate a block's existing names need. It only repoints that block's two `ssl_certificate` lines (and its `# cert-name:` line), so a bespoke block keeps its locations, `if` blocks and headers. A lineage another block also uses is never expanded (`cert_not_owned`); when it is not named after this block, the verb issues a **new lineage named after the block** instead, which is how a block extracted with `--keep-cert` gets its own certificate. |
| `lift-shared SITE [--dry-run] [--json]` | **Moves http-level definitions**: takes `log_format`/`map`/`geo`/`upstream` out of a site file and appends them, once, to `conf.d/nginx-console-shared.conf`. Same http scope either way, so nothing changes for any site; both files gated by one `nginx -t` and one reload, rolled back on failure. It is what makes a block that uses them extractable (§6.11). |
| `extract-block SITE BLOCK [--dry-run] [--keep-cert] [--json]` | **Moves one block**: writes it byte for byte into a managed file of its own and removes it from the old one, with one `nginx -t` gate and one reload, rolling both files back on failure. Issues a certificate for the moved block when it was sharing one, and moves the block's port-80 redirect with it (§6.10). |
| `register NAME [NAME]... [--dry-run] [--json] [--share] [--adopt]` | **Additive**: register names with acme-dns and return the CNAME target to create. Writes only `registrations.json` (atomic, 0600, one backup); no nginx write, no certificate, no reload. `--share` adds the credentials to the JSON for the console to copy to the other host; `--adopt` writes the registrations read from **stdin**, which is how the second host gets the same account without a second API call or a password in argv. |
| `disable SITE [--dry-run] [--json]` | Archive a copy of the vhost, remove its `sites-enabled` entry (never `sites-available`), `nginx -t`, one reload; a failure restores the entry. Refuses a hand-written file (`not_managed`). |
| `enable SITE [--dry-run] [--json]` | Recreate the `sites-enabled` entry from `sites-available`, same gate, restoring on failure. |
| `archives SITE [--json]` | List the archived copies that belong to one site file, newest first, with path, size, time and sha256. Every write that replaces a vhost first saves a `pre-<stamp>-<file>` copy (so every change can be undone from the console); flat archives are pruned to the newest 20 per file. Ownership is exact: `app` never lists `disabled-…-my-app`. |
| `restore SITE ARCHIVE [--dry-run] [--json]` | Copy an archived file back over `sites-available/<site>`, `nginx -t`, one reload; the previous file is restored on failure. |
| `inventory --json` | Read-only snapshot of nginx, certs, sites, renewal visibility and recent errors (§5.8). |
| `test [--json]` | `nginx -t`, for a human; not reachable from the console (§4). |
| `list` | human text, unchanged. |
| `prepare`, `remove` | forwarded to legacy. |

### 5.3 Site model

A **site** is one managed vhost file `sites-available/<primary>` (symlinked in `sites-enabled`; new
files carry no `.conf`, and discovery accepts either name) holding **one or more server blocks**.
Every block is an HTTPS server block whose `server_name` lists that block's names, proxying to one
upstream, and every block owns **its own certificate lineage**, named after the block's primary name
and covering all of that block's names. Each block is paired with a `listen 80` redirect block for the
same names (`add` and `add-block` write it; `add-names` keeps it in step), because a managed file has
no other port-80 listener and `http://newname` would otherwise fall through to the default server. A
file with one block is the common case; `add-block` appends another without touching the existing text.

A file counts as **managed** only when its leading header carries the marker — not when the words
appear somewhere in a comment — because that is what decides whether the helper may edit it.

The header written by the helper, once per block (the first line of the file is still the marker):

```
# managed-by: nginx-add-proxy
# site: app.example.com

# block: app.example.com
# names: app.example.com www.example.com
# upstream: 127.0.0.1:8080
# max-body: 64m
# cert-name: app.example.com
server { … }
```

Files written by the old tool, and hand-written files, are read the same way: a block without its own
`# block:` group is described from its own body (`server_name`, `proxy_pass`, `client_max_body_size`,
`ssl_certificate`). A name is taken if it appears in any block of any enabled file, so a new block can
never duplicate a name that another block already serves — including another block of the same file.

### 5.4 Validation (helper is authoritative; the app validates identically before queuing)

| Value | Rule |
|---|---|
| name | lowercase after normalising; labels `[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?`; at least 2 labels; last label not all digits; total ≤ 253; **no wildcards** in v1; punycode (`xn--`) only; max **25 names per site** |
| port | integer 1–65535 |
| `--host` | `^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$` |
| `--max-body` | `^[1-9][0-9]{0,5}[kKmMgG]?$` |
| any value | must not start with `-`; passed to certbot/nginx only after validation; no shell strings anywhere |

Two restrictions live in the **console**, not in the helper, so the human CLI keeps working on any
domain:

- **Suffix.** A name must end in one of `config.allowed_suffixes` (default `planckly.com`) with at
  least one label in front, so `loyalty.game.planckly.com` passes and `foo.example.com` is rejected at
  the form and again in `validate.py`. Without this the form would accept a name that cannot possibly
  pass the acme-dns prerequisite, and the operator would read "CNAME not found" as a certificate fault.
- **Upstream.** `upstream_host` must be one of `config.upstream_hosts`; the helper only checks the
  shape of the address.

Shared test vectors live in `tests/vectors/names.json` and are used by **both** the helper tests and
the app tests so the two validators cannot drift; the suffix and allow-list cases are app-only and
live in `tests/app/test_validate.py`.

### 5.5 `add` algorithm

1. Take a non-blocking `flock` on `/run/nginx-add-proxy.lock`; busy → exit 7.
2. Normalise and validate. Reject (exit 6 `name_in_use`) any name present in `server_name` of **any**
   enabled vhost, not only `<name>.conf`. Reject (exit 6 `site_exists`, hint `add-names`) if the site
   file exists.
3. Certificate decision:
   - an existing lineage whose SANs cover **all** names → `cert.mode = "reuse"` (`foreign: true`);
   - else if `live/<primary>/` already exists → exit 6 `lineage_conflict`;
   - else `cert.mode = "issue"`, new lineage named `<primary>` covering all names, primary first.
4. Prerequisites (only for `issue`): for each name, acme-dns registration present in
   `/etc/letsencrypt/acme-dns/registrations.json` **and** `dig +short CNAME _acme-challenge.<name>`
   equals the registered fulldomain. Missing → exit 3 `prereq_missing` with per-name detail. The
   installed auth hook (`/usr/local/bin/acme-dns-hook`) must also be executable, else exit 3
   `hook_missing` — the console's timeline marks that as the certificate step, because the DNS
   check already passed. Never print `registrations.json` contents. The console's later hosts for
   one change pass `--dns-checked`: the helper still requires this host's local registration and
   hook (so a missing credential copy is caught), but it skips the CNAME lookup because the first
   host checked that shared DNS record once.
5. `--dry-run`: emit the plan (§5.6) and stop. No certbot, no writes.
6. Issue (if needed), write the vhost via temp file + rename, symlink, `nginx -t` (failure → remove
   symlink, archive the file, exit 5), reload, loopback probe of **every name** with
   `curl --resolve NAME:443:127.0.0.1` (probe failure is a warning, not an error).

### 5.6 `add-names` algorithm

1. Lock, validate, load the site (must be managed; else exit 6 `not_managed`). New names = requested
   minus current; none left → exit 2 `nothing_to_add`. Reject names used by other vhosts.
2. Certificate decision:
   - every new name already in the certificate's SANs → `cert.mode = "covered"` (no certbot);
   - else the lineage must be **owned**: lineage name equals the site primary, and no other vhost
     references it. Not owned → exit 6 `cert_not_owned` (never expand a shared lineage such as `api2`);
   - `cert.mode = "expand"`: `certbot certonly --cert-name <site> --expand -d <current cert SANs>
     -d <new names>` with the same acme-dns and renew-hook flags as `add`. Keep the primary first and
     never drop an existing SAN.
3. Prerequisites for names not already in the SANs (same as `add`), exit 3 on failure.
4. `--dry-run`: emit plan with a unified `vhost.diff`; stop.
5. Back up the vhost **and** `renewal/<site>.conf` to `/root/nginx-add-proxy/<site>-<ts>/`, expand the
   certificate, re-render the vhost with all names, `nginx -t`, reload, probe every name.

| Failure point | State left behind | Exit |
|---|---|---|
| prerequisites | nothing changed | 3 |
| certbot | lineage and vhost unchanged (certbot is atomic) | 4 |
| `nginx -t` after re-render | old vhost restored, rejected file archived; the new (superset) cert stays, which is harmless | 5 |
| reload fails | old vhost restored, `nginx -t`, reload again | 8 |
| probe fails | applied; `ok: true` with a warning | 0 |

### 5.7 Exit codes and JSON envelope

Exit codes: 0 ok · 2 usage/validation · 3 prerequisite missing · 4 certbot failed · 5 `nginx -t`
failed (rolled back) · 6 conflict · 7 busy · 8 reload failed · 9 unexpected.

With `--json`: **stdout is exactly one JSON document**; all human progress text and all certbot
output go to **stderr** (the console streams stderr live). The document always has `schema: 1`,
`ok`, `error` (`null` or `{code, message}`).

`add` / `add-names` (dry-run and apply share the shape):

```json
{
  "schema": 1, "ok": true, "error": null,
  "action": "add", "dry_run": true, "applied": false,
  "site": "app.example.com",
  "names": {"before": [], "after": ["app.example.com", "www.example.com"], "added": ["app.example.com", "www.example.com"]},
  "upstream": {"host": "127.0.0.1", "port": 8080, "reachable": true},
  "cert": {"mode": "issue", "cert_name": "app.example.com", "foreign": false},
  "prereqs": [
    {"name": "www.example.com", "required": true, "registered": true, "cname_ok": false,
     "cname_target": "x.auth.acme-dns.io", "detail": "CNAME not found"}
  ],
  "vhost": {"path": "/etc/nginx/sites-available/app.example.com.conf", "action": "create", "diff": "…"},
  "warnings": [],
  "nginx_test": null, "reload": null, "probes": [], "archived": null
}
```

`cert.mode` is one of `reuse`, `issue` (for `add`) and `covered`, `expand` (for `add-names`).
`vhost.diff` is the full text for `create`, a unified diff for `update`. `reachable` is a 2 s TCP
connect from the helper. After an apply, `applied` is true and `nginx_test`, `reload` (`{ok, output}`),
`probes` (`[{name, status}]`) and `archived` are filled. A failed prerequisite check still returns
the full `prereqs` table with `ok: false`, `error.code: "prereq_missing"`.

### 5.8 `inventory --json`

```json
{
  "schema": 1, "ok": true, "error": null, "generated_at": "2026-12-03T10:00:00Z",
  "nginx": {"active": true, "version": "1.18.0", "test_ok": true, "test_output": "", "started_at": "…"},
  "disk": {"letsencrypt_free_bytes": 0},
  "renewal": {"timer_active": true, "timer_next": "Sun 2026-12-06 03:10:00 UTC",
              "last_log_mtime": "2026-12-05T03:10:00Z"},
  "shared_file": {"file": "nginx-console-shared.conf",
                  "path": "/etc/nginx/conf.d/nginx-console-shared.conf",
                  "exists": true, "included": true, "managed": true,
                  "raw": "# managed-by: …\nmap $http_upgrade $connection_upgrade { … }\n",
                  "raw_bytes": 240, "raw_truncated": false,
                  "definitions": [{"kind": "map", "name": "$connection_upgrade"}]},
  "certs": [{
    "name": "app.example.com", "names": ["app.example.com", "www.example.com"],
    "subject": "CN=app.example.com", "issuer": "…", "serial": "…",
    "not_before": "…", "not_after": "…", "days_left": 61, "renew_hook": true,
    "used_by": ["app.example.com.conf"]
  }],
  "sites": [{
    "file": "app.example.com.conf", "enabled": true, "managed": true,
    "archives": [{"path": "/root/nginx-add-proxy/failed-…-app.example.com.conf",
                  "file": "failed-…-app.example.com.conf", "size": 812,
                  "mtime": "2026-12-05T10:00:00Z"}],
    "error_log": "/var/log/nginx/error.log", "error_tail": ["…last 20 lines…"],
    "managed_info": {"site": "app.example.com", "names": ["app.example.com", "www.example.com"],
                     "upstream_host": "127.0.0.1", "upstream_port": 8080, "max_body": "64m",
                     "cert_name": "app.example.com", "cert_owned": true,
                     "missing_in_cert": []},
    "servers": [{"names": ["…"], "listen": ["443 ssl"], "proxy_pass": "http://127.0.0.1:8080",
                 "root": null, "return": null, "ssl_certificate": "/etc/letsencrypt/live/…/fullchain.pem",
                 "cert_path_exists": true, "locations": 1}],
    "block_list": [{"block": "app.example.com", "names": ["app.example.com"],
                    "cert_name": "app.example.com", "has_cert": true, "custom": [],
                    "shared_uses": ["log_format chatserver"], "routes": []}]
  }]
}
```

`shared_file` is the http-level file a lift writes, read as it is on that host — the site page shows
it verbatim, which is what makes a lift checkable. `shared` (per site) is the http-level directives
that site's own file still defines; a block's `shared_uses` is what it *uses* of them (or of the
lifted file), and the two together are what the console turns into `needs lift`.

Certificates: scan `/etc/letsencrypt/live/*/fullchain.pem` with `openssl x509 -noout -subject -issuer
-serial -startdate -enddate -ext subjectAltName`; `renew_hook` from `renewal/<name>.conf`. Sites:
tolerant brace-counting parser over `sites-enabled/*` (comments and quoted strings handled; `include`
not followed). The helper never outputs private key material. The app derives the flags
(`<30 days`, `expired`, `orphan`, `path missing`, `no renew_hook`, `missing_in_cert`).

### 5.9 Test seams

Every external path and binary is overridable by environment variable (`NAP_NGINX_DIR`,
`NAP_LE_DIR`, `NAP_LE_LOG`, `NAP_ARCHIVE_DIR`, `NAP_LOCK_FILE`, `NAP_CERTBOT`, `NAP_NGINX`,
`NAP_SYSTEMCTL`, `NAP_OPENSSL`, `NAP_CURL`, `NAP_DIG`). `sudo`'s `env_reset` strips them, so the console cannot set
them. Tests point them at a temp tree with stub binaries; **no test ever touches real nginx or
certbot**.

On SIGTERM/SIGINT/SIGHUP the helper restores every file it has written since the last successful
commit, prints what it restored and exits 128+signal. The console starts each job in its own process
group and signals the *group*, so `sudo` dying cannot orphan the root child (killing a process group
owned by root is allowed — only signalling an arbitrary root pid is not).

## 6. Console application

### 6.1 Stack and dependencies

FastAPI, uvicorn (no `[standard]` extras), psycopg 3 (`[binary]`) + `psycopg_pool`, argon2-cffi,
pyotp, cryptography (Fernet), jinja2, python-multipart, segno (pure-Python QR as SVG). Dev only:
pytest, pytest-asyncio, httpx, ruff. Front end: Jinja2 templates, one hand-written
stylesheet, and ~30 lines of JS for `EventSource` only. No htmx, no other library, no CDN, no inline
script: the change page polls itself with `<meta http-equiv="refresh">` while a job is pending.

Single uvicorn process, single worker (the job loop and snapshot loop live in the app lifespan).
Blocking work (argon2, subprocess) never runs on the event loop thread.

Deployed as `vendor/` built off-host: `pip install --target vendor --only-binary=:all:
--platform manylinux2014_x86_64 --python-version <host minor> --implementation cp -r requirements.lock`
(hash-pinned). Byte-compile at install. Budget: `vendor/` ≤ 80 MB; record the real size in the PR.

### 6.2 Layout

```
src/nginx_console/
  __main__.py        serve | migrate | admin {invite,list,disable,set-db-url}
  app.py             app factory, middleware, headers, lifespan (starts loops)
  config.py          load config.json + credentials
  db.py              pool, migrate runner, small query helpers
  security.py        argon2, TOTP (with step), Fernet, token helpers
  auth.py            session dependency, require_role, require_stepup
  validate.py        name/port/host/max-body rules, ChangeRequest model, args_hash
  helper.py          the ONLY place that spawns processes: build argv, run, stream, parse
  jobs.py            queue claim, runner loop, cancel sweep, startup recovery, SSE tail
  inventory.py       snapshot loop, flags derivation
  routes/            auth.py overview.py certs.py sites.py changes.py jobs.py users.py audit.py
  templates/  static/
migrations/0001_init.sql
script/nginx_add_proxy.py        the helper (canonical copy lives in this repo)
script/acme_dns_hook.py          certbot's DNS-01 auth hook (installed at /usr/local/bin/acme-dns-hook)
tests/{helper,app,vectors}/
deploy/{nginx-console.service,sudoers,vhost-snippet.conf,bundle.sh,install.sh,nginx-console-admin}
```

### 6.3 Config (`/etc/nginx-console/config.json`)

```json
{
  "host_id": "api01",
  "hosts": ["api01", "api02"],
  "base_url": "https://nginx.planckly.com",
  "listen": "127.0.0.1:9100",
  "helper": "/usr/local/sbin/nginx-add-proxy",
  "upstream_hosts": [
    {"label": "This server (localhost)", "value": "localhost"},
    {"label": "Server 01 (api01)", "value": "192.168.1.5"},
    {"label": "Server 02 (api02)", "value": "192.168.1.4"}
  ],
  "allowed_suffixes": ["planckly.com"],
  "display_timezone": "Europe/London",
  "deny_ports": [22, 25, 5432, 5433, 9100],
  "snapshot_interval_s": 300,
  "apply_timeout_s": 900,
  "preview_timeout_s": 60
}
```

`hosts` order is the apply order. The file is identical on both hosts except `host_id`; the
snapshot heartbeat carries a `config_hash` so drift is visible. The database URL never goes in this file.

**Upstreams are the LAN addresses, never a docker bridge.** Every container on both hosts publishes its
port on `0.0.0.0`, so `localhost:<published port>` reaches anything on the same host and `192.168.1.5`
/ `192.168.1.4` reach the other server — the pattern the existing `planckly` vhost already uses. Bridge
subnets are deliberately not offered: they are not the same on the two hosts (api01 runs 172.18–172.21,
api02 172.18–172.20, with different owners), so a container IP would make the same site need a different
upstream on each host, and the rendered vhost is meant to be identical on both. `localhost` may resolve
to `::1` first; nginx retries the next address on a refused connection, so an IPv4-only container still
works.

`display_timezone` is what "local" means in the UI (see §6.9). `allowed_suffixes` is the console-side
name restriction from §5.4.

### 6.4 Data model

Plain SQL, applied by `python -m nginx_console migrate` as root: take `pg_advisory_lock`, create
schema `nginx_console` if missing, set `search_path`, apply unapplied `migrations/*.sql` each in a
transaction, record in `schema_migrations`. Run it once per host per deploy: it is idempotent and takes
an advisory lock, so the second host is a no-op — and because there is no health endpoint and no DB
client on the hosts, it is also the only real proof that api02 reaches the database. On start the
service refuses to run if the schema is **behind**; if the database is unreachable at start it still
comes up, logs the failure, and returns the clear login error (§6.5) rather than crash-looping.

```sql
-- migrations/0001_init.sql (unqualified names; the runner sets search_path)
CREATE TABLE users (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  username          text NOT NULL UNIQUE CHECK (username ~ '^[a-z0-9._-]{3,32}$'),
  role              text NOT NULL CHECK (role IN ('operator','admin')),
  password_hash     text,
  totp_secret_enc   bytea,
  totp_enrolled_at  timestamptz,
  totp_last_step    bigint NOT NULL DEFAULT 0,
  invite_hash       text UNIQUE,
  invite_expires_at timestamptz,
  disabled          boolean NOT NULL DEFAULT false,
  failed_count      int NOT NULL DEFAULT 0,
  locked_until      timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  last_login_at     timestamptz
);

CREATE TABLE sessions (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id       uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash    text NOT NULL UNIQUE,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL,
  stepup_until  timestamptz,
  tz_mode       text NOT NULL DEFAULT 'local' CHECK (tz_mode IN ('local','utc'))
);
CREATE INDEX sessions_user ON sessions(user_id);

CREATE TABLE jobs (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id     uuid NOT NULL,
  source_group uuid,
  host         text NOT NULL,
  user_id      uuid NOT NULL REFERENCES users(id),
  kind         text NOT NULL CHECK (kind IN ('preview','apply')),
  args         jsonb NOT NULL,
  args_hash    text NOT NULL,
  depends_on   uuid REFERENCES jobs(id),
  status       text NOT NULL DEFAULT 'queued'
               CHECK (status IN ('queued','running','succeeded','failed','cancelled')),
  exit_code    int,
  output       text NOT NULL DEFAULT '',
  result       jsonb,
  created_at   timestamptz NOT NULL DEFAULT now(),
  started_at   timestamptz,
  finished_at  timestamptz
);
CREATE UNIQUE INDEX jobs_one_running_per_host ON jobs(host) WHERE status = 'running';
CREATE UNIQUE INDEX jobs_one_apply_per_preview ON jobs(source_group, host) WHERE source_group IS NOT NULL;
CREATE INDEX jobs_queue ON jobs(host, status, created_at);
CREATE INDEX jobs_group ON jobs(group_id);

CREATE TABLE host_snapshots (
  host              text PRIMARY KEY,
  taken_at          timestamptz NOT NULL,
  ok                boolean NOT NULL,
  error             text,
  data              jsonb,
  app_version       text,
  config_hash       text,
  refresh_requested boolean NOT NULL DEFAULT false
);

CREATE TABLE audit (
  id       bigserial PRIMARY KEY,
  at       timestamptz NOT NULL DEFAULT now(),
  host     text NOT NULL,
  user_id  uuid REFERENCES users(id) ON DELETE SET NULL,
  username text,
  action   text NOT NULL,
  detail   jsonb NOT NULL DEFAULT '{}',
  ok       boolean NOT NULL
);
CREATE INDEX audit_at ON audit(at DESC);
```

Connection: `psycopg_pool.AsyncConnectionPool` with `options='-c search_path=nginx_console'`. Always the
IP `192.168.2.3`, never the DNS name `db2.prod.planckly.com` (resolves to an unreachable public
address inside prod and shows up as a connect timeout). No DB client tooling is installed on the API
hosts; the app's driver is the only client, and `nginx-console-admin migrate` (idempotent) is the only
direct way to prove a host can reach the database.

### 6.5 Authentication and sessions

| Control | Choice |
|---|---|
| Password | argon2id (`PasswordHasher` defaults), min 12 chars. Unknown usernames still run a dummy verify; one generic error for every login failure. |
| TOTP | RFC 6238, 6 digits, 30 s, ±1 step, **enrolled for every user but not asked at login**. Accept a code only if its step is greater than `users.totp_last_step`; claim it with `UPDATE … SET totp_last_step=$s WHERE id=$id AND totp_last_step < $s` and require one row updated (replay protection). Secret stored Fernet-encrypted. |
| Login | username + password only. A stolen password reads the inventory; it cannot change anything, because every state-changing action needs a code (§ Step-up). |
| Lockout | per username: from the 5th consecutive **password** failure lock for `min(15 min, 30 s × 2^(n−5))`; success resets. A wrong TOTP on a step-up counts too. Progressive, so a stranger cannot hold an account locked for long. |
| Session | random 32-byte token, only its sha256 in the DB; cookie `__Host-nc_session` (`Secure`, `HttpOnly`, `SameSite=Strict`, `Path=/`); idle 8 h, absolute 24 h; new token on login; all of a user's sessions deleted on role change, disable, or access reset. |
| CSRF | `SameSite=Strict` plus: every non-GET must carry an `Origin` that matches `base_url`; reject if missing. Enforced once, in the app middleware, so a new route cannot forget it; a refusal is audited. |
| Step-up | every state-changing POST (apply, cancel, user admin, own password/TOTP change) needs a TOTP code **unless** the session is already stepped up: `sessions.stepup_until > now()`. A successful check sets `stepup_until = now() + 20 min`; login sets nothing (it carries no code), so the first change after signing in asks once and the next 20 minutes do not. One code per window, not one per click. Preview, logout and invite acceptance never need one. |
| Roles | `operator`: everything the product does — see both hosts' certs and sites, add a proxy site, add names to an existing site, trigger a certificate expand, preview, apply, cancel a queued job, change own password and TOTP. `admin`: the same **plus** users and audit. Enforced by one dependency, `require_role`. Denials are audited. |
| Invites | `python -m nginx_console admin invite NAME --role admin` or the admin UI creates a random token (24 h, single use, only its hash stored) and shows `base_url/invite/<token>` once. Accepting it sets the password, enrols TOTP (QR, first-code confirm). Re-inviting an existing user is "reset access": clears password and TOTP, kills sessions. This is also the bootstrap path for the first admin (run as root on the host). |
| Outer limit | none in v1: no `limit_req` on `/login`. Lockout is the only rate control. |

Safety rules in the user admin: an admin cannot disable, demote or reset themselves, and the last
enabled admin cannot be removed.

**The 20-minute window, in words.** Login is password-only. Every state-changing POST — apply,
cancel, user admin, own password/TOTP change — needs a code *unless* this session is already inside
its window. A successful check sets `sessions.stepup_until = now() + config.stepup_seconds`
(20 minutes by default); until then no code is asked. Codes stay single-use: the window removes the
prompt, not the replay protection. The window is a column on the session row in the shared database,
so it survives the load balancer sending the next click to the other host, and it dies with the
session — logout, role change, disable and access reset all delete the session. Preview, logout and
invite acceptance never need a code.

### 6.6 Job queue and runner

Each instance runs one background loop (about every 1 s):

1. **Claim** a job for `HOST_ID` whose dependency (if any) has succeeded:
   ```sql
   WITH next AS (
     SELECT j.id FROM jobs j
     WHERE j.host = %(host)s AND j.status = 'queued'
       AND (j.depends_on IS NULL OR EXISTS
            (SELECT 1 FROM jobs d WHERE d.id = j.depends_on AND d.status = 'succeeded'))
     ORDER BY j.created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
   UPDATE jobs SET status='running', started_at=now() FROM next
   WHERE jobs.id = next.id RETURNING jobs.*;
   ```
   A unique-violation on `jobs_one_running_per_host` means a job is already running: sleep and retry.
2. **Run** via `helper.py` with an argv list, never a shell:
   `["sudo","-n",HELPER,"add",NAME,PORT,"--alias",A,…,"--host",H,"--max-body",M,"--json"]`
   (`--dry-run` added for `preview`). The process starts in its own process group
   (`start_new_session`) and its stderr is streamed line by line into `jobs.output`; stdout is
   parsed as the result JSON into `jobs.result`. Unparseable stdout fails the job
   (`bad_helper_output`).
3. **Finish**: `succeeded` iff exit 0 and `result.ok`; store `exit_code`; persist at most 200 KB of
   output (keep the tail); audit the result; for an `apply`, request an inventory refresh.
4. **Timeout**: `apply_timeout_s` / `preview_timeout_s`; on expiry send SIGTERM to the job's process
   group — `sudo` alone would orphan the root helper — wait 10 s, then SIGKILL the group and mark it
   failed. The waits are awaited, so the event loop is not blocked.
5. **Sweep**: `UPDATE jobs SET status='cancelled' …` for queued jobs whose dependency is `failed` or
   `cancelled`.
6. **Startup recovery**: any `running` job for this host becomes `failed` with the note
   "console restarted while running", otherwise the unique index would block the host forever.
   Re-running `add-names` is safe: it is idempotent through the `covered`/`expand` decision.

Operators may cancel a **queued** job (`POST /jobs/{id}/cancel`, step-up). Running jobs cannot be
cancelled in v1.

### 6.7 Inventory snapshots

A second loop runs `helper.py inventory` every `snapshot_interval_s`, after any finished apply, and
whenever `host_snapshots.refresh_requested` is set for this host, then upserts the row. A snapshot is
**stale** after 3 × the interval; the UI shows it per host and never hides stale data.

### 6.8 The change flow (one click, one chain)

A **change request** is `ChangeRequest`, validated by pydantic, normalised and hashed
(`args_hash` = sha256 of canonical JSON):

```json
{"action": "add", "names": ["app.example.com", "www.example.com"],
 "upstream_host": "127.0.0.1", "port": 8080, "max_body": "64m"}
{"action": "add-names", "site": "app.example.com", "names": ["shop.example.com"]}
```

For `add`, the first name is the primary. `upstream_host` must equal one of `config.upstream_hosts`
(the dropdown); `port` is free text, validated as 1–65535 and not in `deny_ports`; the preview shows
`upstream.reachable` as a warning, not a block.

1. The form posts to its own route. Without a `confirmed` field it renders a **review page**: the
   exact text the helper would write (rendered by the helper's own renderer, `vhostrender.py`, so it
   cannot drift), the one shared DNS step, and the per-host host-specific timeline of steps, all
   pending, with **Begin Process**.
2. **Begin Process** requires the step-up code (§6.5) and creates the whole chain in one group, in
   configured host order: `preview(h1) → preview(h2) → apply(h1) → apply(h2)`. `apply(h1)` depends on
   `preview(h2)`, so a dry run that fails on any host cancels every real run before the first host
   is written; `apply(h2)` then depends on `apply(h1)`. `source_group` on each apply is its own
   preview's id, which the unique index `(source_group, host)` uses to make a second real run per
   host per group impossible. Nothing is written by a `preview` job; the real run runs the same
   validated arguments, created in the same authorized request. The first host's request has the
   normal DNS prerequisite check; every later host's request carries the console-internal
   `dns_checked` flag, which skips only the CNAME lookup (`--dns-checked`), not the local
   registration or auth-hook checks.
3. `GET /changes/{group}` shows one card per host: `Running on host: …`, a sentence naming the phase
   (dry run queued/in progress/failed, real run next/in progress/finished), the timeline, and a link to
   the job log of whichever job the card is showing. The page polls itself every 3 s while a job is
   pending.
4. **A dry run is the check, and it fails on unmet prerequisites** — a missing acme-dns registration or
   an unresolved CNAME makes it exit 3 with the full prerequisite table (§5.5), stopping the chain
   before a certificate call. Because registration and CNAME are per name, the operator-facing DNS
   step is **one change-level step above the host cards**, not one per host: a user icon, one table
   of every name showing its acme-dns registration and CNAME, one **Register** button for names with
   no registration, and, once registered, one record per name with a **Copy** button and one
   **Done**. `POST /changes/{group}/recheck` re-arms the chain with the same stored arguments for
   the hosts whose real run has not succeeded. A host already applied is finished and is never
   re-run just because a later host needed another check. Host cards show only their host-specific
   steps (certificate, vhost, test, reload, probe).
   A chain that *stopped* on a step the helper runs gets the same **Done** on the host card, because
   the failure is fixed on the host (or by lifting a directive) and then the check and the change have
   to run again — and the card carries the helper's own sentence for why it stopped, plus a link to the
   action that unblocks it where the console knows one (`shared_definition` → the lift dialog). The
   failed step is the one the timeline opens, so its details are on screen without a click.
5. **A registration is one account for the cluster, not one per host.** Registering independently on
   api01 and api02 yields two different fulldomains for the same name, and DNS can hold only one, so
   `POST /changes/{group}/register` (step-up) does this: a name the cluster already knows is
   *adopted* here from the sealed row; a name nobody registered is registered here with
   `register --share` (the credentials come back in the JSON of a synchronous run that never reaches
   the jobs table) and stored in `acme_registrations` sealed with the app key; then every other
   unfinished host gets an `adopt` job, chained before the new dry runs, whose runner decrypts the
   row and pipes it to `register --adopt` on **stdin** — never argv, never the job row, never `ps`.
   Hosts that already applied the change are skipped by both the adopt chain and the new dry runs.
6. `GET /jobs/{id}/stream` (SSE; `X-Accel-Buffering: no`, a `: ping` every 15 s) tails the output; the
   job page shows the stream and the final result (names, probes, archived path on rollback).

### 6.9 UI pages and routes

| Route | Role | Purpose |
|---|---|---|
| `GET,POST /login`, `POST /logout` | none, any | password login; the code is asked for changes, not sign-in |
| `GET,POST /invite/{token}`, `POST /invite/{token}/confirm` | none | set password, scan the QR, prove one code; the invite is consumed only by the confirm |
| `GET /` | operator | the host table, the site grid and the all-domains table (filtered in the browser, soonest expiry first) |
| `GET /search?q=` | operator | sites, files, names, certificates and SANs, grouped by kind |
| `GET /certs` | operator | lineages for both hosts with flags; certbot.timer state and last log write per host |
| `GET /sites/new`, `POST /sites/new` | operator | names (first line = primary), upstream dropdown, port, max body, target hosts |
| `GET /sites/{site}` | operator | block cards, *Domains needing attention*, *Shared directives*, *Previous versions*, *File contents* with recent errors; the dialogs are also opened server-side by `?add=`, `?issue=`, `?addblock=`, `?lift=`, `?rename=`, `?disable=`, `?enable=`, `?restore=`, `?help=hosts`, `?cli=blocks` |
| `GET /sites/{site}/add-names` | operator | 302 to `/sites/{site}?add=1` (the dialog); the POST below is the change |
| `POST /sites/{site}/add-names`, `/sites/{site}/blocks`, `/sites/{site}/blocks/{block}/issue`, `/sites/{site}/extract-block`, `/sites/{site}/lift-shared`, `/sites/{site}/disable`, `/sites/{site}/enable`, `/sites/{site}/restore` | operator | one change each, through the chain in §6.8 |
| `GET /changes/{group}`, `POST /changes/{group}/register` (inline), `POST /changes/{group}/recheck` | operator | §6.8 |
| `GET /jobs`, `GET /jobs/{id}`, `GET /jobs/{id}/stream`, `POST /jobs/{id}/cancel` | operator | history, logs |
| `GET,POST /users…` | admin | list, invite, change role, disable/enable, reset access |
| `GET /audit` | admin | paginated, filter by user/action/host/date |
| `GET /tz/{mode}` | operator | writes `sessions.tz_mode`, redirects back |

Response headers on everything: `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `Cache-Control: no-store` on
authenticated pages. No htmx: the change page refreshes with `<meta http-equiv="refresh">` and the
job log uses `EventSource`, so no third-party bundle and no inline style is needed. Autoescape on;
never mark user data `|safe`.

**Time display.** Every timestamp is stored as `timestamptz` (UTC) and rendered from it; nothing is
stored in local time. The header carries a two-state toggle, `Local` / `UTC`, implemented as a plain
`GET ?tz=utc` link that writes `sessions.tz_mode` and redirects back — no JavaScript, so the CSP stays
strict. `local` means `config.display_timezone` (default `Europe/London`), not the server's clock and not
the browser's, because the server cannot read the browser's zone without script. Hours in job output stay
verbatim; only the console's own timestamps are converted.

Audit actions: `login.ok`, `login.fail`, `login.locked`, `stepup.fail`, `stepup.locked`, `logout`,
`request.origin_rejected`, `invite.created`, `invite.password_set`, `invite.confirmed`,
`invite.accepted`, `user.role`, `user.disable`, `user.enable`, `access.reset`, `change.preview`,
`change.apply`, `job.finished`, `job.cancelled`, `authz.denied`.

### 6.10 Extracting a block into its own file

A file that grew too many blocks can be untangled one block at a time, and a hand-written file can
become managed the same way. `extract-block SITE BLOCK [--dry-run] [--keep-cert]`:

- **`add-names` edits one line.** The block's `server_name` (and the `# names:` comment beside it) is rewritten and every other byte stays, so a hand-written body survives; the block card flags the features the simple proxy cannot express (`custom config`). The review page shows that as a git-style diff.
- **The block's bytes move; they are not re-rendered.** Its locations, headers, `if` blocks and
  comments are the reason it was hand-written, so the new file is a managed header plus the block
  exactly as it was. Only the two `ssl_certificate` lines are rewritten, and only when the block gets
  a certificate of its own.
- **Zero downtime, by construction.** nginx serves the config it loaded, so both files are written
  first and the reload happens once, after `nginx -t` passes. If the test fails, both files are put
  back byte for byte, the new file and its `sites-enabled` link are removed, the rejected file is
  archived, and nothing was ever reloaded — a change that fails leaves the running config untouched.
  The whole operation takes the helper lock, so it cannot interleave with another change on the host.
- **The certificate** is decided before anything is written: a block whose lineage is already named
  after it takes that lineage with it (`reuse`); a block sharing somebody else's gets a certificate of
  its own (`issue`, which needs the same prerequisites as any issue — a registration and a resolving
  CNAME, or the change stops at the DNS step); `--keep-cert` shares it deliberately.
- **The old certificate is left alone.** Its SANs still cover the moved names even though nothing
  serves them from it. That is harmless — two valid certificates may cover one name, and browsers do
  not care which was presented — so nothing re-issues it. The console flags it instead: the block on
  the site page shows "also covered by `<lineage>`", with a tooltip saying nothing is removed.
- **The old file stays.** Its other blocks stay where they were, its header is rewritten from the
  block that is now first (that is what `blocks_meta` reads), and if it has no blocks left it stays
  valid and enabled. Deleting a file is still a CLI act, never the console's.
- A name served by another *file* is refused (`name_in_use`); the same name twice inside one file is
  fine, because certbot already writes a `listen 80` redirect block beside every TLS block.

### 6.11 Lifting a file's http-level directives

`log_format`, `map`, `geo` and `upstream` are **http-level**: a site file may define them at the top
and its blocks use them. They are not part of any block, so a block cannot carry them into a file of
its own — and copying them would duplicate the definition, which nginx refuses (`unknown log format`,
or a duplicate-name error). `lift-shared SITE` moves each one, **once**, into
`/etc/nginx/conf.d/nginx-console-shared.conf`, which the host's `nginx.conf` already includes inside
`http {}` before the sites.

- **Safe because it is the same scope.** The directive is http-level in both places, so every site and
  block that used it keeps resolving it; nothing is renamed, reordered or re-rendered, and the block
  texts are untouched.
- **One-time, by construction.** After the move the directive exists exactly once, in conf.d; the
  verb then answers `nothing_to_lift`. A second copy cannot appear without nginx rejecting the config,
  and a definition that already exists globally with *different* text is refused (`already_global`)
  instead of the tool picking one.
- **The same gate as everything else.** The site file and the conf.d file are both written, then one
  `nginx -t`, then one reload; a failed test restores both files and removes the conf.d file if it did
  not exist. It refuses outright (`include_missing`) when `nginx.conf` does not include `conf.d/*.conf`,
  because the lifted directives would simply not be loaded.
- **A prerequisite the console names before you hit it.** A block that uses one of its file's
  http-level directives cannot move until it is lifted, and the console says so on the block card
  (`needs lift`) and in the move dialog, where the move button is disabled with the reason. The
  helper still refuses the split itself (`shared_definition`) if it is asked anyway, because the
  console is not the only caller.
- The console offers the lift from the site page: a panel names the directives the file defines and a
  dialog explains the move, then the usual review → Begin Process chain.
- **The lift is visible afterwards, per host.** The panel does not disappear with the site-file
  directives: it lists, for each host, whether `conf.d/nginx-console-shared.conf` exists, what it
  defines, which blocks of this file use each definition, and its exact text (the inventory ships the
  file), and it adds `not loaded` when `nginx.conf` does not include `conf.d/*.conf`. A lift that was
  never made, or did not survive, is therefore a fact on the page rather than a memory — which is what
  "I already lifted it" needs in order to be checkable.

## 7. Security invariants (each has a test)

1. No route accepts a path, a shell string or raw nginx text; subprocess argv is built only in `helper.py`.
2. A value reaches the helper only after `validate.py`; the helper re-validates (shared vectors).
3. Apply cannot run without a matching, fresh, successful preview by the same user.
4. State-changing POSTs outside the 20-minute step-up window, without a valid unreplayed TOTP code, are
   refused and audited.
5. The helper never prints private keys or `registrations.json`; the console never reads either.
6. `operator` cannot reach `/users` or `/audit`; every denial is audited.
7. `nginxadmin` has no read access under `/etc/nginx` or `/etc/letsencrypt`.
8. The upstream host is always an allow-listed value; `deny_ports` is enforced server-side.
9. Every non-GET carries an `Origin` matching `base_url`; the middleware refuses and audits it, so no
   route can be the one that forgot.
10. A console outage never affects nginx; a DB outage only blocks logins, with a clear error.

## 8. Deployment

Build off-host with `deploy/bundle.sh` (tarball: `src`, `vendor`, `static`, `templates`,
`migrations`, deploy files); install with `deploy/install.sh` as root (extract to a new directory,
swap, byte-compile, restart). Do not deploy while a job is `running` (the script checks the DB).

**Rotating the database password** is an outside event (done from pgAdmin, not by the console).
`nginx-console-admin set-db-url` takes the new URL on stdin — never as an argument, so it does not land
in shell history — proves it with a `SELECT 1` through the same driver, then writes
`/etc/nginx-console/database_url` via a temp file and an atomic rename (0600 root) and prints the exact
`systemctl restart nginx-console` line. A URL that fails the check is never written, and the value is
never echoed back.

Cutover: neither host serves `nginx.planckly.com` today — both vhosts `proxy_pass` to a dead `:9000`
and the name is not in use, so there is no traffic to protect and no change window to negotiate. The
edit is still per host, atomic, with a backup and an `nginx -t` gate.

**api01 first, then api02**, on each host:

| # | Step |
|---|---|
| 0 | `nginx -t` passes and `curl -s 127.0.0.1:9100/login` returns the console (start the service first, or the vhost only moves from one 502 to another) |
| 1 | `cp -a /etc/nginx/sites-available/nginx.planckly.com.conf{,.bak-<ts>}` |
| 2 | rewrite the file **once**: `proxy_pass http://127.0.0.1:9100;`, drop `proxy_next_upstream`, drop the `Upgrade`/`Connection` `proxy_set_header` pair (the console streams with SSE, which needs no upgrade — this is what removes the `$connection_upgrade` dependency below), and on api02 delete the `upstream nginxui_planckly` block in the *same* edit (it is still referenced by `proxy_pass`, so removing it first cannot pass `nginx -t`); rewrite the header comment |
| 3 | `nginx -t` — on failure restore the `.bak` and stop; no reload |
| 4 | `systemctl reload nginx` (never restart) |
| 5 | `openssl s_client -servername nginx.planckly.com -connect 127.0.0.1:443 \| openssl x509 -noout -serial` shows the same serial; `curl -sk --resolve nginx.planckly.com:443:127.0.0.1 https://nginx.planckly.com/login` returns the login page |

Untouched by this edit: `listen 443 ssl`, both `ssl_certificate` paths, `options-ssl-nginx.conf`,
`ssl_dhparam`, HSTS, `client_max_body_size`, `location = /healthz`, and every `proxy_set_header`.
**Rollback** per host: restore the `.bak`, `nginx -t`, reload — back to the current state.

The result on api02 also drops its pri→self fallback chain, so both files end up the same shape: one
TLS server block proxying to `127.0.0.1:9100`.

Optional extra layer for a public admin endpoint: `ssl_verify_client` (mTLS) or basic auth on this
vhost. TLS terminates on the host nginx, so it works despite the passthrough LB.

No rate limiting in v1. There is deliberately no `limit_req` on `/login`: lockout is the only rate
control, and `$server_name` would be the only usable key anyway (the LB destroys the client IP). If it is
ever added, `limit_req_zone` must sit in `http` context — the top of the vhost file, outside any server
block.

### Backups

A dedicated job per host, deliberately **not** an extension of `nginx-ui-backup` (that job belongs to
the retired panel and pulls `/etc/nginx` to the gateway):

```
/root/work/nginx-console/backup.py             root:root 0700   one file, whole job
/etc/systemd/system/nginx-console-backup.service            oneshot
/etc/systemd/system/nginx-console-backup.timer              daily 03:10 ±10 min, Persistent=yes
/root/work/nginx-console/backups/<host>-<date>.tar.gz      0600, /etc/nginx-console inside, 30 kept
```

The archive holds `config.json`, `secret.key` and `database_url`. Losing `secret.key` makes every TOTP
secret in the database unreadable, so this is the one thing that must be restorable. The console's SQL
tables are **not** in it: neither host has `pg_dump` and installing one is out of scope, so the database
is restored by re-inviting users (audit history is the only real loss). The archives stay on the host
they came from, which protects against an edited or deleted `/etc/nginx-console` but not against losing
the host. Nothing is written to `/root/db_backup`.

## 9. Risks

| Risk | Mitigation |
|---|---|
| Public app that can publish hostnames and reload nginx | no config editor, upstream allow-list, TOTP step-up per 20-minute window, preview-bound apply, lockout, audit, one sudo'd binary with fixed subcommands |
| Password alone reads the inventory and job logs | accepted: login is password-only; every write needs a TOTP step-up, so a stolen password cannot change nginx. Session theft is bounded by the 8 h idle / 24 h absolute expiry |
| Operator exposes an internal service | `upstream_hosts` allow-list and `deny_ports`; arbitrary hosts require editing root-owned config |
| Shared DB is a single point of failure | accepted; nginx is unaffected; logins fail fast with a message |
| Both hosts issue against one acme-dns TXT record | chained jobs (one host at a time); helper `flock` |
| Let's Encrypt rate limits on retries (failed validations, duplicate cert sets) | retries are manual; the runbook says to fix the cause first |
| acme-dns registration exists on only one host | preview checks per host and shows the exact gap |
| Mid-apply restart | startup recovery marks the job failed; helper rolls back on SIGTERM; apply is re-runnable |
| Helper regression (it is a port) | parity tests against the bash script's rendered vhost; fake-root end-to-end tests |
| Per-host config drift | `config_hash` and `app_version` in the heartbeat, shown on the overview |
| Backups stay on the host that produced them | accepted for v1: the archive protects against an edited or deleted config, not against losing the host; the database is reconstructible by re-inviting |
| The console vhost depends on `$connection_upgrade`, which is defined inside the `planckly` site file | removed rather than tracked: the console's only stream is SSE, which needs no upgrade header, so the cutover drops the `Upgrade`/`Connection` pair and the vhost stops depending on that map (`deploy/vhost-snippet.conf` is the target shape) |

## 10. v2 candidates

- ~~`prepare` from the UI (acme-dns registration replicated to both hosts through an encrypted DB
  column)~~ — done: `register` from the step, sealed in `acme_registrations`, adopted by the other
  host (§6.8).
- Remove a name from a site.
- Upstream dropdown populated from running containers.
- `stub_status` panel; `certbot renew --dry-run` button; expiry alerts into existing monitoring.
- A database dump inside the backup job, once a client on the hosts is acceptable; today the database is
  restored by re-inviting users.
- An off-site copy of `/root/work/nginx-console/backups` (the archive currently never leaves the host).
