# nginx-console — this host

What runs here, where everything lives, and how to put it back. Written by `install.sh` from
`deploy/README-host.md`, so it cannot drift from the installer (a test compares the two).

The console is a small admin UI for this host's nginx: it shows the certificates and vhosts,
and publishes a container behind one or more hostnames by running the helper below. Two
hosts (api01, api02) each run their own copy; they share one Postgres database, and a click
that lands on either host is rendered from both hosts' snapshots.

## The map

| Path | What it is |
|---|---|
| `/opt/nginx-console` | the running code tree: `src/`, `vendor/` (wheels), `script/`, `deploy/` |
| `/opt/nginx-console.prev` | the tree that was installed before this one — the rollback |
| `/etc/nginx-console/config.json` | non-secret configuration; `host_id` differs per host |
| `/etc/nginx-console/secret.key` | Fernet key for the TOTP secrets in the database. **Identical on both hosts**; losing it makes every TOTP secret unreadable |
| `/etc/nginx-console/database_url` | `postgresql://…?sslmode=require`, 0600 root. Never in the repo, never echoed by any command |
| `/etc/sudoers.d/nginx-console` | the thirteen helper commands the service user may run as root |
| `/etc/systemd/system/nginx-console.service` | the console service |
| `/etc/systemd/system/nginx-console-backup.service` | the backup job (oneshot) |
| `/etc/systemd/system/nginx-console-backup.timer` | runs the backup job daily at 03:10 |
| `/usr/local/sbin/nginx-add-proxy` | the helper: the only thing that writes nginx config and certificates |
| `/usr/local/sbin/nginx-add-proxy-legacy` | the old bash tool; the human CLI for `prepare` and `remove` |
| `/usr/local/sbin/nginx-rename-site` | host CLI that drops a legacy `.conf` suffix from a vhost file; not reachable from the console |
| `/usr/local/bin/acme-dns-hook` | certbot's DNS-01 auth hook: publishes a name's challenge token to acme-dns and waits for the authoritative nameserver to answer with it. Installed here, so a host needs no separate hook setup |
| `/etc/letsencrypt/acme-dns/registrations.json` | one acme-dns account per name (file 0600 root, directory 0700). **Register** in the console writes it; acme-dns cannot list or recover registrations, so never delete it |
| `/root/work/nginx-console/README.md` | this file |
| `/root/work/nginx-console/bin/nginx-console-admin` | root admin CLI: `migrate`, `invite`, `list`, `disable`, `enable`, `set-db-url` |
| `/root/work/nginx-console/backup.py` | the backup job (see below) |
| `/root/work/nginx-console/backups` | archives: `<host>-<date>.tar.gz`, 0600, 30 kept |
| `/root/work/nginx-console/releases` | release tarballs, `SHA256SUMS` and the `NOTES.md` that shipped with them |
| `/root/work/nginx-console/vhost-snippet.conf` | reference vhost for the console behind the load balancer |
| `/run/nginx-add-proxy.lock` | the helper's lock file; a busy lock means a run is in progress (exit 7) |
| `/root/nginx-add-proxy` | the helper's rollback archives: `<site>-<timestamp>/` holding the previous vhost |

A few paths are referenced but not written by `install.sh`: the vhost this console is meant to
be served from, `/etc/nginx/sites-available/nginx.planckly.com.conf`, the TLS material it
uses — `/etc/letsencrypt/live/nginx.planckly.com/fullchain.pem` and
`/etc/letsencrypt/options-ssl-nginx.conf` — and the optional acme-dns endpoint overrides in
`/etc/letsencrypt/acme-dns/hook.json`. The cutover edits that vhost in place; see
`vhost-snippet.conf` for the target shape and `RUNBOOK.md` for the sequence.

## Service

- Listens on `127.0.0.1:9100`; nginx on this host terminates TLS and proxies to it.
- Runs as `nginxadmin`, no home, no shell, no permission on the nginx or Let's Encrypt trees.
- `systemctl status nginx-console`
- `journalctl -u nginx-console -n 50 --no-pager`
- After any change to `config.json` or the secrets: `systemctl restart nginx-console`.

The unit deliberately has no `ProtectSystem`, `ProtectHome`, `ReadOnlyPaths`,
`RestrictAddressFamilies` or `NoNewPrivileges`: the sudo'd root child inherits the sandbox and
needs to write the nginx and certificate trees and run certbot.

## The helper and what it may do

`nginxadmin` may run exactly these as root, without a password:

    nginx-add-proxy add *          publish a new site (names + upstream)
    nginx-add-proxy add-block *    add a server block to an existing managed file
    nginx-add-proxy add-names *    add names to an existing block, expanding its certificate
    nginx-add-proxy issue-cert *   issue a certificate for names that exist without coverage
    nginx-add-proxy extract-block * move one server block into its own managed file
    nginx-add-proxy lift-shared *   move a file's http-level directives into conf.d (once)
    nginx-add-proxy register *     register names with acme-dns; prints the CNAME to create
                              (--share / --adopt: move one registration between hosts)
    nginx-add-proxy inventory --json   the read path; also reports nginx -t

`prepare` and `remove` are **not** on that list on purpose: `prepare` and `remove` are the human
CLI, run as root from a shell with `nginx-add-proxy-legacy`. `register` is the console's own,
narrower version of `prepare`: it writes only `registrations.json` (atomically, 0600, with a
backup), never touches nginx, never issues a certificate and never reloads. Every helper run is
journaled in the `jobs` table, and the console can only ask for the thirteen commands above.

## acme-dns

The console issues certificates through certbot's manual DNS-01 plugin, and that needs two files
`install.sh` puts in place:

- `/usr/local/bin/acme-dns-hook` — the hook, shipped in the release as `script/acme_dns_hook.py`.
  It is the path every renewal conf records, so replacing it on a redeploy (the previous copy is
  kept beside it as a `.bak-<timestamp>` file) does not disturb existing lineages.
- `/etc/letsencrypt/acme-dns/registrations.json` — one account per name, written by **Register**
  in the console. It is created empty on a fresh host and never overwritten: this is the only copy
  of those credentials on the host, and acme-dns has no API to list or restore them.

The hook talks to the public service by default. To use another acme-dns instance, put
`{"api": "...", "auth_ns": "..."}` in `/etc/letsencrypt/acme-dns/hook.json`; the hook reads it on
every run and `install.sh` never writes that file. Do not edit the installed hook itself.

## Backups

- `nginx-console-backup.timer` fires daily at 03:10 (±10 min, `Persistent=true`), after the
  existing 02:30 nginx-ui backup. It is a local job, not a pull.
- One archive per day in `/root/work/nginx-console/backups`, holding exactly `config.json`,
  `secret.key` and `database_url`. Older than 30 days is deleted.
- Run it by hand: `/usr/bin/python3 /root/work/nginx-console/backup.py --dry-run`, then without
  `--dry-run`. A same-day re-run replaces the file rather than adding a second one.
- Restore: `tar -xzf <archive> -C /etc/nginx-console` after stopping the service, then start it
  again. The database is **not** in the archive — there is no `pg_dump` on these hosts. Users
  are restored by re-inviting them (`nginx-console-admin invite`), which is why `secret.key`
  is the file that matters most.

## Database

`192.168.2.3:5433`, database `nginx_console`, role `nginx_console`, `sslmode=require`; the
password lives only in `/etc/nginx-console/database_url`. There is no database client on this
host: the app's driver is the only client, and
`/root/work/nginx-console/bin/nginx-console-admin migrate` (idempotent, advisory-locked) is the
only way to prove this host can reach it.

## Redeploy

From the build host:

    bash deploy/bundle.sh
    scp /root/work/nginx-console/releases/nginx-console-<version>.tar.gz <this host>:/root/work/nginx-console/releases/

On this host:

    sha256sum -c SHA256SUMS            # in /root/work/nginx-console/releases
    /opt/nginx-console/deploy/install.sh /root/work/nginx-console/releases/nginx-console-<version>.tar.gz

`install.sh` refuses while a job is running, stages the new tree, swaps it, re-installs the
helper, the acme-dns hook, sudoers and units, runs `migrate`, restarts the service and probes
`127.0.0.1:9100`. It never overwrites the configuration, the secrets or an existing
`registrations.json`.

## Rollback

    systemctl stop nginx-console
    rm -rf /opt/nginx-console && mv /opt/nginx-console.prev /opt/nginx-console
    /opt/nginx-console/deploy/install.sh --no-restart /root/work/nginx-console/releases/<previous tarball>
    systemctl start nginx-console

The third line re-installs the helper, sudoers and units from the previous release; the second
restores the code. The acme-dns hook stays in place through that rollback — it reads the same
`registrations.json` and talks to the same service, so an older console keeps renewing with it.
Reverting the schema is not automatic: migrations are forward-only, so roll back only to a release
that still knows the current schema.

## Where the design lives

`DESIGN.md` (what is built and why), `PLAN.md` (the order it was built in),
`RUNBOOK.md` (day-to-day operations), `NOTES.md` (every deviation from the design), and
`ADD-PROXY.md` (the helper's contract, including the legacy script it replaced).
