# nginx-add-proxy — add a proxy site in one command

A small host-side tool for the one job that came up repeatedly: **publish a
container port behind a domain, with a working certificate**, on api01 and api02.

It exists because the Nginx UI "Add Site" form is a general nginx editor — a long
form for what is, in practice, ~25 lines of fixed boilerplate plus a `certbot`
run. This does that boilerplate reproducibly, with `nginx -t` gating and
automatic rollback.

It does **not** manage certificate renewal. Certbot still owns every lineage, and
every lineage carries `renew_hook = systemctl reload nginx`, so renewals take
effect without anyone touching it.

---

## Install

The script lives at `planckly-nginx-ui/nginx-add-proxy.sh` in the repo. On **each**
API host:

```bash
sudo install -m 0755 nginx-add-proxy.sh /usr/local/sbin/nginx-add-proxy
```

Requires: `bash`, `openssl`, `python3`, `curl`, the planckly `$connection_upgrade`
map in `/etc/nginx` (it is in `sites-available/planckly`), and the acme-dns hook
at `/usr/local/bin/acme-dns-hook`.

---

## The workflow, end to end

### 1. Register the name with acme-dns (once, on one host)

```bash
sudo nginx-add-proxy prepare app.planckly.com
```

This registers `app.planckly.com` with acme-dns, merges the credentials into
`/etc/letsencrypt/acme-dns/registrations.json` (backing it up first), and prints
the record to create.

### 2. Create the CNAME at one.com

```
Type:   CNAME
Name:   _acme-challenge.app
Value:  <the fulldomain it printed>
```

A CNAME cannot coexist with a TXT at the same name — delete any stale TXT first.
Then verify:

```bash
dig +short CNAME _acme-challenge.app.planckly.com
```

### 3. Make sure both hosts have the credential

`/etc/letsencrypt/acme-dns/registrations.json` must contain the new domain on
**both** API hosts, because each one renews and issues its own copy.

```bash
# from the host that ran prepare
cat /etc/letsencrypt/acme-dns/registrations.json | \
  ssh root@<other-host> 'cat > /etc/letsencrypt/acme-dns/registrations.json && \
  chmod 600 /etc/letsencrypt/acme-dns/registrations.json'
```

### 4. Point DNS at the load balancer

```
app.planckly.com    A    209.150.154.226
```

No load balancer change is needed — it is TLS-passthrough and forwards every SNI
to both backends.

### 5. Add the vhost on each host

```bash
sudo nginx-add-proxy add app.planckly.com 8080
```

On the second host, run the same command. Both need the vhost and their own copy
of the certificate. Issuance is automatic and sequential; do not run them at the
same moment on both hosts, since they share one acme-dns TXT record.

The command:

1. reuses any local certificate that already covers the name (via SAN check), or
   issues one with `certbot` + the acme-dns hook and a reload deploy hook,
2. writes `/etc/nginx/sites-available/app.planckly.com.conf` and symlinks it,
3. runs `nginx -t` — **on failure it removes the symlink and archives the file**
   in `/root/nginx-add-proxy/`, leaving nginx untouched,
4. reloads nginx (reload, never restart),
5. probes `https://app.planckly.com/` over loopback and warns if the upstream
   isn't answering.

### 6. Verify from outside

```bash
curl -sI https://app.planckly.com/
```

---

## Command reference

| Command | Purpose |
|---|---|
| `nginx-add-proxy prepare <domain>` | acme-dns registration + prints the CNAME to create |
| `nginx-add-proxy add <domain> <port> [--host ADDR] [--max-body SIZE] [--dry-run]` | cert (or reuse) → vhost → test → reload → verify |
| `nginx-add-proxy list` | managed vhosts: domain, upstream, cert expiry, days left |
| `nginx-add-proxy remove <domain> [--purge-cert]` | disable + archive the vhost, reload |
| `nginx-add-proxy test` | `nginx -t` only |

Options for `add`:

- `--host` — upstream address, default `127.0.0.1`. Use `172.17.0.1` if the app
  listens on the host itself rather than a published container port, or a LAN IP
  for another machine.
- `--max-body` — `client_max_body_size`, default `64m`.
- `--dry-run` — prints what it would do, changes nothing, no certbot call.

---

## Safety properties

- **Marker comment.** Every generated file starts with
  `# managed-by: nginx-add-proxy`. `list` and `remove` only touch files with that
  marker, so the shared `planckly` file and any hand-written vhost are never
  modified or deleted by this tool.
- **`nginx -t` gate with rollback.** A bad vhost never reaches `systemctl reload`.
  The rejected file is archived, not deleted, so you can see what failed.
- **No certificate takeover.** It calls `certbot` per name and stops there. It
  never rewrites renewal configs, and it never edits another lineage's cert.
- **Reuses existing certs.** If a lineage already covers the name (e.g. `chat2`
  inside the `api2` SAN set), it reuses it instead of issuing a duplicate.
- **Reload, not restart.** Every path uses `systemctl reload nginx`, so live
  sites are not dropped.
- **Archives.** `/root/nginx-add-proxy/` keeps rolled-back and removed files.

---

## What it deliberately doesn't do

| Not handled | Why / where |
|---|---|
| DNS records | One.com has no usable API for this account; done by hand. The script prints the exact record |
| LB configuration | The LB is passthrough and outside your control; nothing to configure per hostname |
| Certificate renewal | Certbot + `renew_hook`, already in place on all lineages |
| Stats / cert dashboards | `nginx-prometheus-exporter` + Grafana for stats; `certbot certificates` for expiry |

---

## Relationship to Nginx UI (retired 2026-12-03)

The panel was retired after one evening in service: no nginx stats (stub_status is
container-local), no certificate inventory (host certs aren't visible in SFTP
mode), and a site form heavier than this script. Its containers and image are gone
and `/root/work/nginxui` is archived. **This script is now the supported way to add
a proxy site**, alongside certbot for renewal.

For the record, if it is ever revived: the TOTP terminal is a container shell, not
a host shell. Verified on
api01: inside the terminal `hostname` returns the container id (`af239fb4f429`),
`nginx -v` reports the image's bundled `1.31.10` (the host runs `1.18.0`), and
there is no systemd init. So from that terminal you can:

- edit `/etc/nginx` — it is bind-mounted, the same bytes as the host,
- run `curl`, `cat`, `grep` and inspect that tree.

You cannot:

- run `systemctl reload nginx` (no systemd),
- run the host's `nginx -t` (only the container's binary),
- run `nginx-add-proxy` (installed on the host) or `certbot` (not in the image),
- read `/var/log/nginx` or `/etc/letsencrypt` (not mounted — the panel reaches
  those over SFTP, not through the shell).

So "add a domain from the browser without keys" means **the panel's own Sites
editor + its Reload button** (which goes over host control), not the terminal.
Running this script needs a host shell — SSH, or the panel's file editor plus its
reload action if you want to stay in the browser.

Two cautions:

- The panel's site editor can still edit these managed files (they appear as
  normal files in `/etc/nginx/sites-available`). Re-running `nginx-add-proxy add`
  is the supported way to change them — it re-renders from the template.
- `remove` refuses files without the marker, so the panel cannot be used to
  accidentally strand a managed vhost, and this tool cannot delete a hand-written
  one.

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `nginx -t` fails, tool rolled back | `nginx -t` output above the rollback line; the offending file is in `/root/nginx-add-proxy/` |
| `certbot failed — is _acme-challenge... a live CNAME` | CNAME missing/typo, or the registration isn't in `registrations.json` on **this** host |
| `no $connection_upgrade map` | `/etc/nginx/sites-available/planckly` is not enabled; the map lives at its line 2 |
| Loopback check returns `000` | nothing listening on the target port: `ss -ltn \| grep :8080`; check `docker ps` port mapping |
| 404 through the LB but 200 on loopback | vhost missing on the *other* host — the LB balances both |
| Cert mismatch through the LB | one backend lacks the lineage; run `add` there too |
| `vhost already exists` | `remove` it first, or edit the file and re-run with a different port |

---

## Verified example

`nginx.planckly.com` itself is the reference implementation of the same shape:
`listen 443 ssl`, LE cert from acme-dns, `proxy_pass` to a local port, HSTS,
64 MB body, WebSocket upgrade headers. Compare
[nginx.planckly.com.pri.conf](nginx.planckly.com.pri.conf) — the script renders
the same structure with the domain and port substituted.
