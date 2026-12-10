# nginx-console on a dev host

A single-host install for trying the console on a real nginx. It is deliberately smaller than the
production install: no database, no backup timer, no legacy CLI, no tests or docs tree.

## One command

From a checkout, on the dev host, as root:

```bash
sudo deploy/dev-install.sh --suffix example.com
```

It asks for your PostgreSQL URL (input is hidden). Leave it blank to connect in the browser
instead. To keep it non-interactive:

```bash
sudo deploy/dev-install.sh --suffix example.com \
  --db-url 'postgresql://user:password@db.example.com:5432/nginx_console'

# or: start without a database and use /setup
sudo deploy/dev-install.sh --suffix example.com --no-db
```

Then open the URL it prints. If the console listens on `127.0.0.1` (the default) you need a tunnel:

```bash
ssh -L 9100:127.0.0.1:9100 <you>@<dev-host>
# then http://127.0.0.1:9100
```

To bind it to the network instead:

```bash
sudo deploy/dev-install.sh --suffix example.com --listen 0.0.0.0:9100 \
  --base-url http://<dev-host>:9100
```

`base_url` must be the URL you actually open (it is the CSRF origin). Change it later in
`/etc/nginx-console/config.json` and restart the service.

## What it needs

- Ubuntu 22.04/Debian with `nginx` installed and `nginx -t` passing
- Python 3.10+, `sudo`, `curl`, `openssl`; `python3-pip` is installed with apt if missing
- **Your** PostgreSQL database and a role that may create the `nginx_console` schema and tables;
  the installer runs the migrations
- `certbot` and `dig` for certificate issuance and the DNS check (warned about, not installed)
- systemd for the normal install; `--no-systemd` starts it in the background (containers/CI only)

Re-running keeps `config.json`, `secret.key` and `database_url`, and **skips pip** when
`deploy/requirements.in` and the Python version are unchanged. Use `--reinstall-deps` to force a
fresh dependency install.

## The database is yours

Postgres is not in this bundle and the console never starts one. The URL is:

- prompted for (or `--db-url`) at install time: tested with the app's driver, migrations applied,
  then written to `/etc/nginx-console/database_url` (`0660 root:nginxadmin`, readable only by the
  service);
- or entered later at `/setup`, which tests the URL and applies migrations **before** switching;
  the old database is kept until that succeeds, so a typo cannot take the console down.

`/setup` is available in two forms:

1. **First run / `--no-db`**: the installer prints `/setup?token=…`; the token is in
   `/etc/nginx-console/setup_token` and is spent on success. On an empty database the page also
   creates the first admin and shows its one-time invite link.
2. **Later changes**: a signed-in **admin** opens `/setup` and confirms with a TOTP code. The page
   is enabled only in this dev install (`/etc/nginx-console/setup_allowed`); the production
   installer does not create that marker.

If the database URL is wrong after it was saved, recover with root on the host:

```bash
sudo systemctl stop nginx-console
printf '%s\n' 'postgresql://…' | sudo /usr/local/sbin/nginx-console-admin set-db-url
sudo systemctl start nginx-console
```

## What gets installed (and what does not)

| Path | What it is |
|---|---|
| `/opt/nginx-console/src` | the app (templates and static files live inside the package) |
| `/opt/nginx-console/vendor` | the pinned Python dependencies |
| `/opt/nginx-console/script` | the helper |
| `/opt/nginx-console/migrations` | the SQL migrations the installer applies |
| `/etc/nginx-console/config.json` | non-secret configuration |
| `/etc/nginx-console/secret.key` | Fernet key for TOTP secrets (0600 root; systemd loads it) |
| `/etc/nginx-console/database_url` | the URL you supplied |
| `/etc/sudoers.d/nginx-console` | the thirteen helper commands the service may run |
| `/etc/systemd/system/nginx-console.service` | the service |
| `/usr/local/sbin/nginx-add-proxy` | the helper (the only writer of nginx config) |
| `/usr/local/bin/acme-dns-hook` | certbot's DNS-01 auth hook (installed with the console, not set up by hand) |
| `/etc/letsencrypt/acme-dns/registrations.json` | acme-dns accounts, one per name; created empty and never overwritten |
| `/usr/local/sbin/nginx-console-admin` | `migrate`, `invite`, `list`, `disable`, `enable`, `set-db-url` |

Not installed: Postgres or any container, the production backup timer, `/root/work/nginx-console`,
the legacy `prepare`/`remove` CLI, tests, docs, dev fixtures, or the bundle tarball.

## Why the web UI is not the container

The console is not just a UI in front of a remote CLI. On every change it invokes the helper
**locally through sudo**, and that helper must see *this host's* `/etc/nginx`, `/etc/letsencrypt`,
running `nginx`, `systemctl reload nginx`, certbot and the host's resolver. Containerising the
console would mean giving it the host's `/etc/nginx`, `/etc/letsencrypt`, `/root/nginx-add-proxy`
and `/run`, host PID/systemd access (or `nsenter`) so `systemctl reload` reaches the host, plus
sudo inside the container — more privilege than the service user has natively, and a container
restart would not reload the host's nginx. So both parts stay on the host:

```
browser ──► console (host, nginxadmin, 127.0.0.1:9100)
                 │  sudo -n nginx-add-proxy …
                 ▼
            nginx / certbot / acme-dns on this host
                 │
                 ▼
        PostgreSQL (your existing service — the only thing worth containerising)
```

## First sign-in

The installer prints a one-time invite URL when the database had no users (or `/setup` shows it).
Open it, choose a password (12+ characters), scan the TOTP QR, and confirm one code. Login is
password-only; a TOTP code is asked for when you change something (a change window lasts 20
minutes).

Add a site with **+ Add Site**: names must end in the suffix you gave the installer, the upstream
host is `localhost` (or the host IP the installer added), and the review page shows the planned
vhost and every step before anything runs.

## If adding a site says "no $connection_upgrade map"

The generated vhost contains `proxy_set_header Connection $connection_upgrade;`, so nginx needs a
`map` at http level. The installer adds one in
`/etc/nginx/conf.d/nginx-console-upgrade.conf` when none exists. On a host where it was installed
before that change, add it once:

```bash
sudo tee /etc/nginx/conf.d/nginx-console-upgrade.conf >/dev/null <<'EOF'
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
EOF
sudo nginx -t && sudo systemctl reload nginx
```

Then press **Done** on the failed run page (it re-checks) or start the change again.

## Where is "Lift"?

It appears only on the page of a file that **defines** http-level directives (`log_format`, `map`,
`geo`, `upstream`) that its blocks use: **site page → Advanced — shared directives (conf.d) →
Lift Them To conf.d**. The console only lists files in `/etc/nginx/sites-available` (enabled or
not); a vhost that exists only in `conf.d` or only as a symlink in `sites-enabled` is not a site
page it can lift from. To find the file that defines a directive:

```bash
sudo nginx -T 2>/dev/null | grep -B3 'log_format chatserver'
sudo grep -Rl 'log_format chatserver' /etc/nginx/sites-available
```

Lifting is not needed to **add a new site** — only the map above is. It is what unblocks extracting
a block that uses `log_format`/`map` from the file that defines them.

## Proxy only, then certbot over HTTP

On **+ Add Site**, choose **“Not yet — HTTP-only proxy”** under *certificate*. The console writes a
port-80 proxy, reloads nginx and shows the exact command for the ACME **HTTP** challenge, both on
the review page and on the new site page:

```bash
sudo certbot --nginx --redirect --cert-name <primary> -d <name> -d <alias>…
```

Run it as root on the dev host (if `certbot --nginx` is not available, install `python3-certbot-nginx` first). The certbot nginx plugin needs port 80 reachable and DNS for the
names pointing at that host; it adds TLS to the managed vhost and reloads nginx itself. Refresh the
site page afterwards — the certificate and its coverage appear there.

This is separate from the default **ACME DNS** flow, which uses the console's Register button and a
CNAME record. Use HTTP only if this host terminates the challenge itself.

### Add names without reissuing the certificate

**Add Names** has a second checkbox: *“Add the names only — no ACME DNS certificate now”*. It edits
only `server_name` / the `# names:` line (no DNS registration, no certbot). The review page shows
the certbot **HTTP** command for the whole block, and the site page shows the same command under
“Names not covered by …” until the certificate is refreshed:

```bash
sudo certbot certonly --nginx --expand --cert-name <lineage> -d <every name> \
  --deploy-hook 'systemctl reload nginx'
```

It needs port 80 and the certbot nginx plugin; `certonly` leaves the vhost alone because it already
points at the lineage, and the deploy hook reloads nginx. Refresh the console afterwards.

## Hosting the console itself

Do **not** add the console through its own **+ Add Site** form. Port `9100` is in `deny_ports` on
purpose: a console that manages its own vhost can lock you out when that vhost is broken, and it
is a bootstrap loop. Create the vhost by hand instead (replace the names before running):

```bash
sudo tee /etc/nginx/sites-available/nginx-console-dev.planckly.com >/dev/null <<'EOF'
server {
    listen 80;
    listen [::]:80;
    server_name nginx-console-dev.planckly.com;

    location / {
        proxy_pass http://127.0.0.1:9100;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        # the job log is an SSE stream: do not buffer it
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        add_header Cache-Control "no-store" always;
    }
}
EOF
sudo ln -sf /etc/nginx/sites-available/nginx-console-dev.planckly.com \
            /etc/nginx/sites-enabled/nginx-console-dev.planckly.com
sudo nginx -t && sudo systemctl reload nginx

# port 80 must answer for this name; certbot's nginx plugin adds TLS and the redirect
sudo certbot --nginx --redirect -d nginx-console-dev.planckly.com

# the console must know the URL it is opened at (CSRF origin), then restart it
sudo sed -i 's|"base_url": ".*"|"base_url": "https://nginx-console-dev.planckly.com"|' \
  /etc/nginx-console/config.json
sudo systemctl restart nginx-console
```

Open `https://nginx-console-dev.planckly.com`. The tunnel URL (`http://127.0.0.1:9100`) stops
working after the `base_url` change, because it is now a foreign origin.

If you really want to manage the console vhost from the console itself, remove `9100` from
`deny_ports` in `config.json`, restart, and use Add Site's HTTP-only option. Be aware of the
lock-out: a mistake in that vhost can only be fixed from the shell.

## Reverse proxy (optional)

Copy `deploy/vhost-snippet.conf`, change `server_name` and the certificate paths, point
`proxy_pass` at `127.0.0.1:9100`, set `base_url` to `https://<name>`, and restart the console.
Keep `proxy_buffering off` for the job log stream.

## Updating and uninstalling

Re-run the installer with the new checkout; it keeps `config.json`, `secret.key` and
`database_url`. To remove everything:

```bash
sudo systemctl disable --now nginx-console 2>/dev/null || true
sudo rm -f /etc/systemd/system/nginx-console.service /etc/sudoers.d/nginx-console
sudo rm -f /usr/local/sbin/nginx-add-proxy /usr/local/sbin/nginx-console-admin
sudo rm -rf /opt/nginx-console /etc/nginx-console
sudo systemctl daemon-reload
```

Your database and the nginx files the helper wrote are untouched.
