# nginx-console — runbook

Day-to-day operations on api01 and api02. Every command is run **on the host** unless it says
"from the build host". Paths are the installed ones; `deploy/README-host.md` is the map.

Conventions: `sudo` means root on that host. The console is at
`https://nginx.planckly.com` once cut over, and on `127.0.0.1:9100` on the host itself.

---

## 0. First install on a host

Nothing below works until three files exist in `/etc/nginx-console`. `install.sh` creates
`config.json` from the example and warns about the other two; it never invents them.

`install.sh` also places the acme-dns pieces the console needs, so a host does **not** need the
separate hook setup from the old TLS runbook:

* `/usr/local/bin/acme-dns-hook` — certbot's DNS-01 auth hook, shipped in the release
  (`script/acme_dns_hook.py`). It is the path every renewal conf records, including lineages that
  existed before the console, so installing over an existing host keeps those renewing.
* `/etc/letsencrypt/acme-dns/registrations.json` — one acme-dns account per name. Created empty
  (0600, directory 0700) only when absent and **never** overwritten; **Register** in the console
  fills it. Keep it: acme-dns cannot list or recover registrations.

**a. `config.json`** — check `host_id` matches this host (`api01` or `api02`). Everything else
must be identical on both hosts (the snapshot heartbeat compares a hash of it and shows
"config drift" on the overview when they diverge).

**b. `secret.key`** — a Fernet key, **identical on both hosts**, because both decrypt the same
TOTP secrets from the shared database. Generate it once on the first host and copy it to the
second:

    python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    # write the value to /etc/nginx-console/secret.key (0600 root), then:
    scp root@api01:/etc/nginx-console/secret.key root@api02:/etc/nginx-console/secret.key

Read the value once, write it once, then forget it. Losing it makes every TOTP secret in the
database unreadable, and the only copy is the one inside the nightly backup archive.

**c. `database_url`** — `postgresql://nginx_console:<password>@192.168.2.3:5433/nginx_console?sslmode=require`,
written through the admin CLI so the password never lands in shell history:

    printf '%s\n' 'postgresql://…' | /root/work/nginx-console/bin/nginx-console-admin set-db-url

It proves the URL with a `SELECT 1` through the app's own driver before writing it, and fails
without writing anything if the database cannot be reached.

**d. Migrate and start on each host** (idempotent, advisory-locked; on the second host it is a
no-op and at the same time the only direct proof that host reaches the database):

    /root/work/nginx-console/bin/nginx-console-admin migrate
    systemctl restart nginx-console

**e. Invite the first admin** (root, on either host — the database is shared):

    /root/work/nginx-console/bin/nginx-console-admin invite you --role admin

It prints a one-time URL valid for 24 hours. Open it, set a password (12+ characters), then
enrol TOTP by scanning the QR and entering one code to confirm.

---

## 1. Signing in, and the step-up window

Login is **password only** — no code. Every *change* (apply, cancel, user admin, changing your
own password or TOTP) asks for a TOTP code **once**, and then not again for 20 minutes on that
session. The window lives on the session row in the database, so it survives the load balancer
sending your next click to the other host; logging out, being disabled, or a role change ends
it immediately. Reading (inventory, sites, certificates, job logs) never asks for a code.

A code is single-use even inside the window: replay protection is separate from the prompt.

Roles: `operator` does everything the product does; `admin` also sees Users and Audit.

---

Testing a real issuance off production: see [TESTING.md](TESTING.md).

## 2. Add a site

1. **+ Add a site** in the sidebar. Names: one per line or comma separated, **the first line is
   the primary** (it names the file and the certificate). Every name must end in
   `planckly.com`. Upstream: one of the allowed values (`localhost`, `192.168.1.5`,
   `192.168.1.4`) plus the port the container publishes.
2. The **review page** shows the vhost that will be written, **one shared DNS setup** above the
   host cards, and then the per-host steps in order, with **Begin Process** at the top. It has not
   run anything yet.
3. **Begin Process** (TOTP unless the window is open) starts a two-phase chain. First the helper
   runs `--dry-run` on **every** selected host, in configured host order, api01 first — checking the
   local acme-dns credentials, the certificate mode and the rendered file. The **first host checked**
   resolves the shared CNAME once (`--dns-checked` tells every later host that lookup already
   passed; it still verifies its local credentials and hook). Only after every host's check passes
   do the real runs start, one host at a time in the same order. A failed check on any host cancels
   **every** real run, so no host is left half-applied. Each job streams the helper's own output.

A failed dry run is never a console bug: read the step that is marked. `prereq_missing` means the
name is not registered or its CNAME does not resolve — see §3.

**Done resumes; it does not redo finished hosts.** A real run that succeeded has already changed
that host for this change. `Done` and `Register` now skip it, check only the hosts still
unfinished, and never re-run `add` on a host that already has its site file. If a run stopped
after one host applied, use §4.2.

## 3. Add a name to an existing site (and the prerequisites per name)

**One acme-dns registration per name for the cluster, not per host.** Registering twice (once on each
host) produces two different targets, and DNS can hold only one, so the console registers once and
copies the account to the other host. The only manual act left is creating the DNS record.

From the browser, the run and review pages show **one DNS setup card above the host cards** — one
table, one record per name and one action — because DNS is not host-specific. If the registration is
missing, the card offers **Register** once; pressing it registers here, copies the account to every
other unfinished host in this change, and comes back with the record and a **Copy** button. It is
never repeated per host. Then:

1. Create that CNAME at one.com — `_acme-challenge.<name> CNAME <target>`. A CNAME cannot coexist
   with a TXT at the same name, so delete a stale TXT first.
2. Confirm from the first host checked (or any host): `dig +short CNAME _acme-challenge.shop.planckly.com`
3. Press **Done** once on the shared DNS step. Nothing is issued until that CNAME resolves; the
   first host checks it and later hosts reuse the result. Done re-runs only the hosts that have not
   already applied this change.

The CLI path still exists for a host with no console reachable, or for a batch:

    sudo nginx-add-proxy prepare shop.planckly.com     # forwarded to the legacy CLI
    #   _acme-challenge.shop.planckly.com  CNAME  <id>.auth.acme-dns.io
    # then copy registrations.json to the other host:
    scp root@api01:/etc/letsencrypt/acme-dns/registrations.json root@api02:/etc/letsencrypt/acme-dns/

`register` and `prepare` write the same file, so the two paths are interchangeable.

The hook needs no configuration for the public acme-dns service. To point a host at its own
instance, write `{"api": "...", "auth_ns": "..."}` to `/etc/letsencrypt/acme-dns/hook.json`;
`install.sh` never writes that file, and a redeploy leaves it alone.

The certificate that covers the block is expanded, never replaced: the primary stays first and
no existing name is dropped. If the block shares a certificate it does not own, the preview
refuses with `cert_not_owned` — that is deliberate; a shared lineage must not be rewritten for
one site's benefit. If the name is already covered, the mode is `covered` and no certificate
call is made at all.

## 4. When issuance fails

| Symptom in the job output | Cause | What to do |
|---|---|---|
| `prereq_missing`, `CNAME not found` | the `_acme-challenge` CNAME is missing, stale, has a trailing dot, or its owner is doubled (`_acme-challenge.<name>.<zone>`) | fix DNS on one.com, wait for TTL, preview again |
| `prereq_missing`, `not registered` | the name was never registered with acme-dns on **this** host | press **Register** on the preview's prerequisites step, or run `prepare` on the host |
| `TimeoutExpired: ... dig ...` or "DNS check unavailable" | the registration exists, but this host got no answer from its local resolver or from 1.1.1.1 in time | the CNAME target is already known — use §4.1 to create the record, then verify host DNS before pressing **Done** |
| `hook_missing` | certbot's auth hook is missing or not executable on this host | reinstall with `deploy/install.sh` (it installs `/usr/local/bin/acme-dns-hook`); do not hand-copy one |
| `certbot failed` (exit 4) | rate limit, a `_acme-challenge` TXT still present, or the acme-dns service is down | fix the cause first; retrying blindly burns rate limit |
| `nginx -t` failed (exit 5) | the rendered vhost does not parse | nothing was reloaded: the previous vhost is back, the rejected file is archived under `/root/nginx-add-proxy/` |
| `busy` (exit 7) | another helper run holds the lock | wait; the console runs one job per host at a time |
| `reload failed` (exit 8) | nginx refused to reload | the old vhost was restored; check `journalctl -u nginx` |

The helper is the authority on all of this: `sudo nginx-add-proxy add ... --dry-run --json`
reproduces any decision outside the console, and `inventory --json` shows what nginx really
has.

### 4.1 Recovering a CNAME that was never shown

A registration is written and saved **before** the DNS check runs, so a failed or timed-out check
does not lose it. The target is in `registrations.json` on the host whose console handled the
**Register** click; the other host gets a copy through the `adopt` job. Do not press **Register**
again: the name already has one account.

On **each** host, print only the target for the name (this does not print credentials):

    sudo python3 -c 'import json; print(json.load(open("/etc/letsencrypt/acme-dns/registrations.json")).get("haymo.planckly.com", {}).get("fulldomain", ""))'

One host prints `<id>.auth.acme-dns.io`. At one.com create:

    _acme-challenge.haymo.planckly.com  CNAME  <that target>

If one.com asks for a host that is relative to the zone, enter `_acme-challenge.haymo` — **not**
the full name. Entering the full name there saves
`_acme-challenge.haymo.planckly.com.planckly.com`, which no resolver will ever query for the
challenge.

Then confirm from **each** host that at least one resolver answers — the local resolver is what the
helper normally uses, and the public fallback is bounded now:

    dig +time=2 +tries=1 +short CNAME _acme-challenge.haymo.planckly.com
    dig +time=2 +tries=1 +short CNAME _acme-challenge.haymo.planckly.com @1.1.1.1

Press **Done** on the step. If both commands are empty, fix name resolution/egress on that host
before pressing Done; Done only re-runs the same check. If the local resolver answers, the check
never needs 1.1.1.1, so a blocked public resolver cannot hold the run back.

Releases from 2026-12-20 make the helper catch resolver timeouts and still return each name's
`cname_target`, so the record stays visible even when the DNS check cannot complete. Deploy to
both hosts (§9); the timeline marks such a step unverified rather than done.

### 4.2 One host has the site, the other does not

Symptom: the site page says the site is **on api01** and pressing **Done** on the run page fails
with `sites-available/<site> already exists — use add-names to extend it`. Before the
2026-12-22 release, `Done` re-armed the whole chain. The earlier attempt had already created the
site on api01, so the retry only collided with its own work and never reached api02.

**Before that release is deployed (immediate recovery):** create the missing copy with **+ Add a
site**, using the same name, upstream, port and max body that api01 has, and **untick api01** so
only api02 is selected. The shared acme-dns registration is already on api02 and the CNAME is
public, so api02's own dry run, certificate and vhost complete without touching api01. The site
page then shows the site on both hosts. Do **not** press Register again.

**Once both hosts run the 2026-12-22 release:** pressing **Done** on the original run is enough.
It skips every host whose real run already succeeded, checks only the missing host (api02 in this
example), and applies the change there.

These are **alternatives, not steps to combine**. If you created api02 through a new Add Site,
leave the old two-host run alone. Its history still has no successful apply for api02, so pressing
Done there after the release would try to add api02 again and fail on the existing site file.

## 5. Users

| Task | How |
|---|---|
| Add a user | Users → invite (`admin`) or `nginx-console-admin invite NAME` as root |
| Change a role | Users → the user's role control (TOTP) |
| Turn a user off | Users → disable (TOTP), or `nginx-console-admin disable NAME`; all their sessions die |
| Reset a password / TOTP | Users → reset access, or `nginx-console-admin invite NAME` (re-invites an existing user: clears password and TOTP, kills sessions) |
| Locked out after failed logins | it clears itself: the lock grows as `30s × 2^(n−5)`, capped at 15 minutes. To clear it now, reset access as above |
| Lost the last admin | `nginx-console-admin invite NAME --role admin` as root on either host |

Nobody can disable, demote or reset themselves, and the last enabled admin cannot be removed.

## 6. Rotate the database password

Rotating happens in pgAdmin, outside this product. Then, **on each host**:

    printf '%s\n' 'postgresql://nginx_console:<new>@192.168.2.3:5433/nginx_console?sslmode=require' \
        | /root/work/nginx-console/bin/nginx-console-admin set-db-url
    systemctl restart nginx-console

`set-db-url` proves the new URL with `SELECT 1` before writing it and never echoes it. Do api01
first and confirm a login works before touching api02; the old password must keep working until
both hosts have been restarted.

Nothing else needs rotating. Do **not** regenerate `secret.key` unless you are prepared to
re-enrol every user's TOTP: it decrypts all of them.

## 7. Restore the configuration from a backup

    systemctl stop nginx-console
    tar -xzf /root/work/nginx-console/backups/<host>-<date>.tar.gz -C /etc/nginx-console
    systemctl start nginx-console

The archive holds `config.json`, `secret.key` and `database_url` and nothing else. The database
is **not** in it — there is no `pg_dump` on these hosts. If the database is lost, restore it
from its own backups; if you only lose the users, re-invite them (audit history is the only
real loss).

Check an archive without unpacking it: `tar tzf <archive>`.

## 8. Local / UTC

The toggle in the top bar flips the display zone for **your** session. Local means
`display_timezone` in `config.json` (Europe/London), not the server's clock and not your
browser's. Job output is never converted — hours there are the helper's own.

## 9. Redeploy and roll back the console

From the build host: `bash deploy/bundle.sh` (records the size and a sha256; the budget is
80 MB and the current tree is 38 MB). Copy the tarball into
`/root/work/nginx-console/releases/` on the host, then:

    sha256sum -c SHA256SUMS
    /opt/nginx-console/deploy/install.sh /root/work/nginx-console/releases/nginx-console-<version>.tar.gz

`install.sh` refuses while a job is running, stages the new tree, swaps it, re-installs the
helper, the acme-dns hook, sudoers and units, runs `migrate`, restarts the service and probes the
port. It never overwrites `/etc/nginx-console`. To roll back, see the block `install.sh` prints at
the end (`/opt/nginx-console.prev` is the previous tree). Migrations are forward-only: roll back
only to a release that still knows the current schema.

## 10. Cut over `nginx.planckly.com` (once per host, api01 first)

Neither host serves this name today, so there is no traffic at risk — but the gate stays.
`/root/work/nginx-console/vhost-snippet.conf` is the target shape.

1. `nginx -t` passes, and `curl -s 127.0.0.1:9100/login` returns the console (start the service
   first, or the vhost only moves from one 502 to another).
2. Back up the vhost: `cp -a /etc/nginx/sites-available/nginx.planckly.com.conf{,.bak-<ts>}`
3. Rewrite it **once**: `proxy_pass http://127.0.0.1:9100;`, drop `proxy_next_upstream`, and on
   api02 remove the `upstream nginxui_planckly` block in the same edit (it is still referenced
   by `proxy_pass`, so removing it first cannot pass `nginx -t`).
4. `nginx -t` — on failure restore the `.bak` and stop; do not reload.
5. `systemctl reload nginx` (never restart).
6. `openssl s_client -servername nginx.planckly.com -connect 127.0.0.1:443 | openssl x509 -noout -serial`
   shows the same serial as before, and
   `curl -sk --resolve nginx.planckly.com:443:127.0.0.1 https://nginx.planckly.com/login`
   returns the login page.

**Rollback:** restore the `.bak`, `nginx -t`, `systemctl reload nginx`. One host at a time.

## 11. Housekeeping: the `.conf` suffix

Files still named `app.planckly.com.conf` work (nginx includes `sites-enabled/*`), but the
console uses the file name as the site's identity, so they show with an amber ⚠. Dropping the
suffix is a **host** operation, dry run first:

    sudo /usr/local/sbin/nginx-rename-site --dry-run
    sudo /usr/local/sbin/nginx-rename-site --apply                 # every file that needs it
    sudo /usr/local/sbin/nginx-rename-site --apply --site <file>   # just this one

It renames the file, repoints the symlink, runs `nginx -t`, and puts both back if nginx
refuses; it never edits the contents and never touches a name that already has no suffix.

## 12. Never

- Delete or rename a live vhost or certificate from the browser. The console only adds;
  removals stay on the CLI (`nginx-add-proxy-legacy remove`).
- Edit anything under `/opt/nginx-console` on a host. Redeploy instead.
- Regenerate `secret.key` (it invalidates every TOTP secret in the database).
- Add `ProtectSystem`, `ProtectHome`, `ReadOnlyPaths`, `RestrictAddressFamilies` or
  `NoNewPrivileges` to the unit: the sudo'd helper inherits the sandbox and will fail mid-apply.
- Hand-edit `/usr/local/bin/acme-dns-hook` or delete
  `/etc/letsencrypt/acme-dns/registrations.json`. The hook is installed by `deploy/install.sh` (a
  redeploy replaces it and keeps the old copy beside it); endpoint overrides belong in
  `/etc/letsencrypt/acme-dns/hook.json`, and the registrations file is unrecoverable if lost.
- Deploy while a job is running. `install.sh` refuses; do not work around it.

## 7. Move a block into its own file

Use it to untangle a file that has grown too many blocks, and to turn one hand-written block into a
managed site. **Blocks** on the site page → **Move To Its Own File** on the block you want.

What happens, in order:

1. A review page: the block, the file it leaves, and whether the certificate moves with it or a new
   one is issued.
2. **Begin Process**. On each host the helper writes the new file (header plus the block's bytes),
   removes the block from the old one, tests with `nginx -t`, and reloads **once**. nginx keeps
   serving the old config until that reload; a failed test restores both files and reloads nothing.
3. If the block was sharing a certificate, the new site gets its own (so the name must be registered
   with acme-dns and its CNAME must resolve — the DNS step will say so). The old certificate is left
   alone: it still lists the moved names, which is harmless. The site page shows
   "also covered by &lt;lineage&gt;" on that block so the overlap is visible.
4. Tick **Keep the shared certificate** to skip the new certificate entirely; the same flag is shown.

**Before the move, the block may need a lift.** If the block uses a `log_format`, `map`, `geo` or
`upstream` that its file defines at the top, the block card says **needs lift** and the move dialog
will not offer the move: the new file cannot load a directive that lives outside the block, and
copying it would duplicate the definition nginx refuses. The **Shared directives** panel above the
blocks is where it is fixed — **Lift Them To conf.d** moves each directive once, into
`conf.d/nginx-console-shared.conf`, which every site already loads. The same panel then shows, per
host, the file it wrote, what it defines, which blocks use it and its exact text, so you can check
the lift against the host rather than remember it. If it says **not loaded**, that host's `nginx.conf`
does not include `conf.d/*.conf` and the lift would not take effect; fix that include first.

A chain that stops is not a dead end: the run page shows the helper's sentence for why, and **Done**
on that host re-checks and applies only the hosts whose real run has not succeeded. Fix the step it
points at first — the failed step is the one the timeline opens.

The old file is never deleted, even when the move leaves it with no blocks: it stays valid and
enabled, and removing it is a deliberate CLI act.
