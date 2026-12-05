# nginx-console — implementation plan

For a coding agent. Read `DESIGN.md` completely first; it holds every decision, schema, contract and
route. This file only orders the work. Section references (§) point into `DESIGN.md`.
Status: phases 0–5 implemented and packaged; phase 6 (the hosts) not started. Current state: `NOTES.md`; review: `REVIEW-2026-12-05.md`. · 2026-12-03

## 0. Working rules

1. **You have production access, and that is the risk.** `api01` and `api02` carry live applications;
   nginx there serves real traffic for the other vhosts. Work one phase at a time, and inside a phase:
   state the exact commands and the rollback point *before* running anything that changes a host, then
   run it, then verify against the task's **Done when** line. Never batch host changes across phases.
   Tasks tagged **[host]** run on `api01`/`api02` — you execute them, after announcing the commands and
   the rollback point for that step. Tasks tagged **[owner]** need the human: anything in a browser,
   MFA/TOTP enrolment, DNS, pgAdmin, or a decision. Stop and ask rather than guess.
2. **Never touch what is not in scope.** On a host: no `apt` installs, no edits to `/etc/nginx` except
   the one vhost in Phase 6 (with its `.bak` and `nginx -t` gate), no `systemctl restart nginx` (only
   `reload`, and only where this plan says so), no changes to the other sites in
   `/etc/nginx/sites-available/planckly`, and nothing at all against the production database except the
   console's own `nginx_console` database. Helper tests use the fake-root seams (§5.9); app tests use a
   throwaway local Postgres 17 (for example `docker run postgres:17`) via `TEST_DATABASE_URL`, never
   `192.168.2.3`.
3. Follow `DESIGN.md`. If you must deviate, or two sections conflict, stop at that task, write the
   problem in `NOTES.md`, and continue only with the part that is unaffected.
4. One task = one commit, tests included. Run `ruff check` and `pytest` before each commit. A task is
   done only when its **Done when** line holds.
5. Subprocesses are spawned only in `helper.py` (app) and inside the helper (certbot, nginx, openssl…),
   always as argv lists, never through a shell.
6. No secrets in the repo: no DB URL, no keys, no real tokens. Use obvious fakes in tests.
7. Prefer the standard library and the dependencies listed in §6.1. Ask before adding another.

**Inputs the owner must provide before Phase 1:** the current `nginx-add-proxy.sh` (already in
`planckly-nginx-ui/`), `ADD-PROXY.md`, `/etc/nginx/sites-available/planckly` (for the
`$connection_upgrade` map), and the console vhost **from each host** —
`/etc/nginx/sites-available/nginx.planckly.com.conf`. There is no `.pri`/`.sec` pair: both hosts use the
same filename and the files differ (api02 carries an `upstream nginxui_planckly` block, api01 does not).
Without the script and a vhost, T1.4 cannot be done faithfully.

**Decided (change `DESIGN.md` §2 first if this is wrong):** helper ported to Python; **two roles** —
`admin` does everything, `operator` does all site/certificate work but not users or audit; server-rendered
UI; one site = one vhost file = one certificate lineage; no health endpoints of any kind; names restricted
to `*.planckly.com`; upstreams only `localhost`, `192.168.1.5`, `192.168.1.4`; login is password-only and
TOTP guards changes with a 20-minute window; destructive operations stay on the CLI.

## 1. Phase 0 — setup and owner gates (parallel with Phase 1)

- [x] **T0.1 Source control.** `git init` in `nginx-console/` (not the parent — the other runbooks stay
      out of it), a `.gitignore` for `__pycache__/`, `*.pyc`, `vendor/`, `NOTES.local.md`, and one commit
      with `DESIGN.md` + `PLAN.md`. **Done when** `git log --oneline` shows one commit and
      `git status` is clean. Every later task is a commit on top.
- [x] **Recorded 2026-12-03 on both hosts** (`NOTES.md`): `python3` 3.10.12, `x86_64`, systemd 249,
      `openssl` 3.0.2, `dig`/`certbot`/`curl`/`flock`/`sudo` all present, ports 9100 and 9000 free,
      `/root` 0700, `/root/work` present, 13–14 GB free. Re-check only if a host is rebuilt;
      `deploy/bundle.sh` takes the Python minor and platform from here.
- [x] **[host]** Create `nginxadmin` on both hosts (§4, `-r -U -M -s /usr/sbin/nologin`). Generate
      `secret.key` once (`python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
      on a dev machine), copy the **same** file to `/etc/nginx-console/secret.key` (0600 root) on both
      hosts. Write `/etc/nginx-console/database_url` (0600 root) with the existing credentials, host
      `192.168.2.3`, port 5433, `sslmode=require`.
- [x] **[host]** Create `/root/work/nginx-console/{releases,bin,backups}` (0700 root) on both hosts —
      the one place root-only artefacts live (bundles, the admin CLI, the backup job and its archives).
- [x] **[host]** Prove api02 reaches the DB by running `nginx-console-admin migrate` there as well
      (idempotent no-op). There is no health endpoint and no DB client on the hosts, so this is the
      only direct check.
- [x] **[owner]** Register the DNS names for the first real site (below) — the CNAMEs and the acme-dns
      registration copy that the console cannot do. This is the only Phase 0 item that is genuinely
      the human's.

## 2. Phase 1 — the helper (`script/nginx_add_proxy.py`)

Everything here runs offline against fake roots. Spec: §5.

- [x] **T1.1 Scaffold + seams.** Single-file stdlib-only helper with `#!/usr/bin/python3 -I`, argument
      parsing, the `NAP_*` environment overrides, `flock`, and the JSON envelope/exit-code plumbing
      (§5.7). Create `tests/helper/conftest.py` with a fixture that builds a temp `nginx/` and
      `letsencrypt/` tree plus stub `certbot`, `nginx`, `systemctl`, `openssl` (or real openssl),
      `curl`, `dig`.
      *Done when:* `nginx-add-proxy test --json` runs against the stubs and returns the envelope.
- [x] **T1.2 Validation.** Implement §5.4. Create `tests/vectors/names.json` (valid and invalid names,
      ports, hosts, max-body, leading `-`, injection strings such as `127.0.0.1; }`).
      *Done when:* the helper passes every vector.
- [x] **T1.3 `inventory`.** Cert scan, renewal-hook detection, tolerant nginx parser, managed-header
      parsing including legacy single-line markers, `cert_owned`, `missing_in_cert`. Schema §5.8.
      Fixtures: a multi-block shared file like `planckly`, a managed legacy file, a managed new-format
      file, an orphan cert, an expired cert, a vhost pointing at a missing cert path.
      *Done when:* golden JSON tests pass and no output contains `PRIVATE KEY`.
- [x] **T1.4 `add` (single and multi-name).** Port the bash behaviour first, then add `--alias`.
      Reuse the **existing vhost template verbatim**, with `server_name` as a list on both server
      blocks; write the full header (§5.3). Implement §5.5 including `name_in_use`, `site_exists`,
      `lineage_conflict`, prerequisites, dry-run plan, atomic write, `nginx -t` rollback, reload, probes
      for every name.
      *Done when:* (a) for a single-name site the rendered vhost is byte-identical to the bash script's
      `--dry-run` output (golden test; whitespace-only header additions allowed); (b) a 3-name `add`
      issues one certificate with the primary first and all names as SANs (assert the stub certbot argv);
      (c) every `add`-related row of the test matrix in section 8 of this file passes.
- [x] **T1.5 `add-names`.** §5.6: `covered` vs `expand`, `cert_not_owned`, backups, re-render,
      rollback table.
      *Done when:* tests cover covered/expand/not-owned/nothing-to-add/name-in-use, certbot argv keeps
      every existing SAN and the primary first, and each failure row leaves the stated state.
- [x] **T1.6 Signals and concurrency.** SIGTERM trap with rollback of a half-applied vhost; a second
      concurrent run exits 7.
      *Done when:* tests send SIGTERM mid-run (stub certbot sleeps) and assert the vhost and symlink
      are restored; two parallel runs yield one exit 7.
- [x] **T1.7 Legacy forwarding.** Rename the old script to `nginx-add-proxy-legacy` in the install
      layout; `prepare` and `remove` `os.execv` into it; `list` text output unchanged.
      *Done when:* a test shows `prepare`/`remove` argv reach the legacy stub unchanged.
- [x] **T1.8 [host] Manual check on api01.** Install the helper next to the legacy script (do not
      replace anything live), run `inventory --json` and `add NAME PORT --dry-run --json` for a name that
      does not exist yet. Compare with `nginx-add-proxy-legacy list`.
      *Done when:* the owner reports the output matches reality. **Gate for Phase 3.**

## 3. Phase 2 — app skeleton, DB, auth

Spec: §6.1–6.5. Needs only a local Postgres.

- [x] **T2.1 Project + config.** `pyproject.toml`, `requirements.lock` (hashes), ruff config, package
      layout (§6.2), `config.py` (config.json + `$CREDENTIALS_DIRECTORY`, falling back to
      `/etc/nginx-console/*` and env vars for dev), `python -m nginx_console serve` on 127.0.0.1:9100.
      *Done when:* the login page renders against the test DB and a login succeeds; with the test DB
      stopped the process stays up and the login page shows the database error without hanging. No
      health endpoint is added — see `DESIGN.md` §1 non-goals.
- [x] **T2.2 Migrations.** `0001_init.sql` exactly as §6.4, the runner with advisory lock, version check
      at start, `migrate` command.
      *Done when:* migrate is idempotent, two concurrent runs both finish cleanly, the service refuses to
      start on a behind schema.
- [x] **T2.3 Security primitives.** `security.py`: argon2 (threadpool), TOTP with step and replay claim,
      Fernet, token generation and hashing, and the step-up window helper
      (`mark_stepup(session, 20 min)` / `stepup_ok(session)`), which is the only place the 20 minutes is
      defined.
      *Done when:* unit tests cover replay refusal, ±1 step window, wrong code, key mismatch failing
      closed, and that a session inside its window passes without a code while one at or past the boundary
      does not.
- [x] **T2.4 Login, sessions, lockout.** §6.5: single login form **without a TOTP field**, generic
      errors, dummy verify for unknown users, progressive lockout, session cookie flags, idle/absolute
      expiry, Origin check, security headers (§6.9), and the `Local`/`UTC` toggle writing
      `sessions.tz_mode`.
      *Done when:* the auth rows of the test matrix pass.
- [x] **T2.5 Invites + admin CLI.** Invite acceptance (password, QR via segno, first-code confirm),
      `admin invite/list/disable`, `deploy/nginx-console-admin` wrapper, "reset access", and
      `admin set-db-url` (URL on stdin, `SELECT 1` proof, atomic 0600 write, prints the restart command,
      never echoes the URL — §8).
      *Done when:* a new admin can be created from the CLI and complete enrolment in a test; an invite
      cannot be reused or used after expiry; `set-db-url` refuses a bad URL without touching the file and
      replaces a good one with mode 0600.
- [x] **T2.6 Roles, step-up dependency, audit.** `require_role`, `require_stepup` dependency (asks for a
      code only outside the window), audit writer, `authz.denied` events.
      *Done when:* an operator gets 403 on `/users` and `/audit` and the denial is in `audit`.

## 4. Phase 3 — queue, snapshots, read pages

Spec: §6.6, §6.7, §6.9. Start only after T1.8 so real output shapes are known.

- [x] **T3.1 `helper.py`.** Build argv from a validated `ChangeRequest`, run under `sudo -n`, stream
      stderr, parse stdout JSON, timeouts, SIGTERM-to-sudo cancellation. Tests run it against the fake
      helper script (a small Python script that emits canned stdout/stderr/exit codes).
      *Done when:* tests cover success, nonzero exit, invalid stdout, timeout, and that argv never goes
      through a shell.
- [x] **T3.2 Queue.** Claim query, chained `depends_on`, cancel sweep, startup recovery, output append
      and 200 KB tail cap, one running job per host. The claim runs inside a `SAVEPOINT`: without it a
      violation of `jobs_one_running_per_host` aborts the transaction, so catch it, roll back to the
      savepoint and retry on the next tick.
      *Done when:* tests simulate two "hosts" against one DB: a chained api01→api02 pair runs in order,
      an api01 failure cancels api02, a second running job on the same host is impossible, and a
      restart mid-job marks it failed.
- [x] **T3.3 Snapshots.** Snapshot loop, `refresh_requested`, staleness, `config_hash`/`app_version`,
      flag derivation (`<30 days`, expired, orphan, path missing, no renew_hook, `missing_in_cert`).
      *Done when:* given canned inventory JSON for two hosts the overview, `/certs` and `/sites` render
      both hosts, mark a stale host, and show every flag.
- [x] **T3.4 Templates and base UI.** Base layout, the plain per-widget scripts (no htmx — decided
      2026-12-03), the stylesheet, overview, certs and sites pages.
      *Done when:* pages render without any inline script or style and pass the CSP.

## 5. Phase 4 — the change flow

Spec: §6.8. This is the product.

- [x] **T4.1 `ChangeRequest` + hashing.** Pydantic models for `add` and `add-names`, normalisation
      (lowercase, de-dupe, primary first, sorted rest), `args_hash`, `deny_ports`, upstream allow-list,
      shared vectors.
      *Done when:* the same vectors the helper uses pass in the app, and equal requests hash equal.
- [x] **T4.2 Preview.** the review page and `GET /changes/{group}` (the page refreshes itself),
      per-host
      result cards: prerequisites table with the exact CNAME to create, `cert.mode`, added names, diff,
      warnings, `reachable`.
      *Done when:* with the fake helper, previews for two hosts render, a prerequisite failure on one
      host is shown per name, and an unselected host creates no job.
- [x] **T4.3 Apply.** **Begin Process** on the review page behind `require_stepup`; verifies freshness,
      ownership, success of every preview and no earlier apply (unique index); creates chained jobs;
      stores nothing from the request except the group id and, when one was needed, the code.
      *Done when:* a stale preview, another user's preview, a failed preview, and a second apply are all
      refused and audited; an apply inside an active step-up window succeeds with no code field, and one
      outside it without a code is refused and audited.
- [x] **T4.4 Live logs.** `GET /jobs/{id}/stream` SSE with keepalive, job pages, job list,
      queued-job cancel behind `require_stepup`.
      *Done when:* a test client receives incremental output and the terminal status event.
- [x] **T4.5 Forms.** `/sites/new`: names textarea (first line primary; newline or comma separated),
      **upstream dropdown from `config.upstream_hosts`**, **free-text port**, max body, host checkboxes.
      `/sites/{site}/add-names` with current names, coverage and a textarea; an **Add names** button on
      every managed site in `/sites`.
      *Done when:* a request with an upstream not in the list, a denied port, or a name outside
      `allowed_suffixes` is rejected server-side, and adding names to a managed site works end to end
      against the fake helper, including the `covered` case (no certificate change) and the `expand` case.

## 6. Phase 5 — users, audit, packaging

- [x] **T5.1 Users and audit pages.** Admin-only list, invite, role change, disable/enable, reset
      access, with the self-protection rules (§6.5); audit page with filters and pagination.
- [x] **T5.2 Packaging.** `deploy/bundle.sh` (wheels via `pip install --target … --only-binary=:all:`
      for the recorded Python minor and platform, byte-compiled, tarball), `deploy/install.sh`,
      `deploy/nginx-console.service`, `deploy/sudoers`, `deploy/vhost-snippet.conf`,
      `deploy/nginx-console-admin`, `deploy/nginx-console-backup.{sh,service,timer}`,
      `deploy/README-host.md`.
      *Done when:* `visudo -cf deploy/sudoers` passes, `systemd-analyze verify` passes for all three
      units, the service unit contains none of the forbidden sandbox directives (a test greps for
      them), and the bundle size is recorded in `NOTES.md` (budget 80 MB).
- [x] **T5.3 Runbook** (`RUNBOOK.md`): invite the first admin; add a site; add a name to a site
      (including the `prepare` + CNAME + registration copy that must precede it, per name, on each
      host); what to do when certbot or a CNAME check fails; reset a user; rotate the database password
      (`nginx-console-admin set-db-url` on both hosts, then restart, then log in); rotate nothing else
      without reading the `secret.key` warning; restore `/etc/nginx-console` from an archive; what the
      `Local`/`UTC` toggle does; roll back the vhost cutover.
- [x] **T5.4 Backup job.** `deploy/nginx-console-backup.sh` — `tar czf` of `/etc/nginx-console` (and
      nothing else) into `/root/work/nginx-console/backups/<host>-<date>.tar.gz`, 0600, then
      `find … -mtime +30 -delete` — plus a `.service` (`Type=oneshot`) and a `.timer`
      (`OnCalendar=*-*-* 03:10:00`, `RandomizedDelaySec=10m`, `Persistent=true`). Staggered after the
      existing 02:30 `nginx-ui-backup`, and a separate job: it writes locally, it is not a pull.
      *Done when:* on a fake root a run produces an archive whose `tar tzf` lists exactly
      `config.json`, `secret.key` and `database_url`; the retention line removes a 31-day-old fixture
      and keeps a 29-day-old one; and a same-day re-run is deterministic (replaces the file, does not
      leave two).
- [x] **T5.5 Host README.** `deploy/README-host.md` — the map of the installation, installed by
      `install.sh` as `/root/work/nginx-console/README.md` (0644). It must list, with the real paths:
      the three config files and what each is for; the app tree and which release is installed; the
      helper and `-legacy`; the sudoers file and the three commands it allows; the unit names, the
      listening address and the journal command; the backup timer, archive directory and retention;
      the database host/port/database/role (never the password); the redeploy and rollback sequence;
      and pointers to `DESIGN.md`, `PLAN.md`, `RUNBOOK.md` and `planckly-nginx-ui/ADD-PROXY.md`.
      *Done when:* a test compares every path named in the README against the paths `install.sh`
      actually writes and fails on a mismatch in either direction — a README listing a stale path is
      worse than none. The database password must not appear anywhere in it.

## 7. Phase 6 — deploy and cutover **[host, phased]**

Nothing here happens in one run. Each bullet is announced with its exact commands and rollback point,
executed, verified, and only then is the next one started — api01 is proved working before api02 is
touched, and the vhost is the last thing changed on each host.

- [ ] Install the helper (keep the legacy script), sudoers, bundle, unit on **api01**; run
      `nginx-console-admin migrate`; create the first admin; start the service.
- [ ] Repeat on api02, including `migrate` (idempotent; it is the only direct proof that api02 reaches
      the DB — there is no health endpoint).
- [ ] Install the backup job and timer on both hosts (`/root/work/nginx-console/backup.sh`), run the
      service once by hand, and confirm the archive lists the three config files.
- [ ] Confirm `/root/work/nginx-console/README.md` on both hosts names only paths that exist (it is
      the first thing anyone reads when they land in that directory).
- [ ] Cut over the `nginx.planckly.com` vhost on each host (`DESIGN.md` §8): api01 first, one atomic
      edit, `nginx -t`, reload, SNI serial unchanged, login page served; then api02. The name is not
      live yet, so there is no window to negotiate — but the gate stays.
- [ ] Confirm logins work when the LB lands on either host
      (`journalctl -u nginx-console | grep -c 'POST /login'` non-zero on both).
- [ ] Add one real test site through the console, then add a second name to it, on both hosts.

## 8. Test matrix (all but the last block are automated)

| Case | Expected |
|---|---|
| Wrong password ×5, then ×6 | progressive lockout begins at the 5th failure; audited; identical error for unknown user |
| Correct password, no code | logs in: the login form has no TOTP field |
| Reused TOTP code on a step-up | refused (step not greater than `totp_last_step`) |
| Operator hits `/users` or `/audit` | 403, audited |
| POST without `Origin` or with a foreign one | refused |
| Apply inside a fresh step-up window, no code field | accepted |
| Apply outside the window with no code, a wrong code, or a reused code | refused, audited |
| Apply without a preview, with a stale one, another user's, a failed one | refused |
| Same preview applied twice | second refused |
| Upstream not in the dropdown list; port 0, 70000, `9100`, `abc` | 400/422, never reaches the helper |
| Name outside `allowed_suffixes` (`foo.example.com`) | rejected in the form and in `validate.py`, never reaches the helper |
| Name `x; }`, leading `-`, wildcard, 26 names | rejected in app and helper (shared vectors) |
| Name already in another vhost | exit 6 `name_in_use`, nothing changed |
| `add` with 3 names | one lineage, primary first, 3 SANs, one vhost with 3 `server_name`s |
| `add-names`, name already in the SANs | `covered`: vhost updated, certbot not called |
| `add-names`, new name | `expand`: all existing SANs kept; vhost lists all names |
| `add-names` on a site using a shared lineage | exit 6 `cert_not_owned`, nothing changed |
| Prerequisite missing on api02 only | api02 preview fails with per-name detail; api01 unaffected |
| certbot fails | exit 4, vhost and lineage unchanged |
| `nginx -t` fails after re-render | old vhost restored, file archived, exit 5 |
| Chained api01 failure | api02 job `cancelled` |
| Two applies on one host | second waits (queue) and never runs concurrently |
| Console restarted during a job | job `failed` with the restart note; next job can start |
| SIGTERM to the helper mid-apply | vhost and symlink restored |
| `inventory` output | no `PRIVATE KEY`; expired cert has negative `days_left` |
| DB down | the service stays up; login shows a clear error and does not hang |
| Backup job, fake root | archive lists exactly the three config files; 31-day archive deleted, 29-day kept; rerun same day leaves one file |
| **Manual, on the hosts [host]** | `sudo -u nginxadmin cat /etc/letsencrypt/live/*/privkey.pem` fails; `sudo -u nginxadmin ls /etc/nginx` fails; the unit runs a full `add` and `add-names` with the sandbox as shipped |

## 9. Definition of done (whole project)

From a browser on `https://nginx.planckly.com`, via either host: an operator logs in with
password + TOTP, adds a site with several server names to one container (upstream chosen from the
dropdown, port typed), previews both hosts, applies with a TOTP code, watches the live log, and sees
the site and one covering certificate on both hosts. They later add another name to that site, the
certificate is expanded rather than replaced, and both hosts show the new name covered. A console
restart or outage never disturbs nginx.