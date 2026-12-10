#!/bin/sh
# One host's boot: seed the fake root, migrate, seed a login, start nginx, start the console.
#
# Order matters and mirrors deploy/install.sh + the unit: nginx first (so `nginx -t` works), then
# migrations, then the console as nginxadmin. The console never writes files; sudo runs the helper
# as root, exactly as on the hosts.
set -eu

HOST_ID="${HOST_ID:?HOST_ID is set by compose}"
DATABASE_URL="${DATABASE_URL:?DATABASE_URL is set by compose}"
SECRET_KEY="${SECRET_KEY:?SECRET_KEY is set by compose}"
LISTEN="${LISTEN:-0.0.0.0:9100}"
SHARED="${SHARED:-/shared}"
CONFIG=/etc/nginx-console/config.json

log() { printf '  [%s] %s\n' "$HOST_ID" "$*"; }

# --- the fake root: certificates the site file references -------------------------------
# The site file is the production one, so its ssl_certificate paths must exist. Self-signed and
# throwaway; the helper only needs the files to be readable and the SANs to be right.
for lineage in api2.planckly.com-0001 arcane.planckly.com promocue.planckly.com \
               loyalty.game.planckly.com chat2.planckly.com; do
    dir="/etc/letsencrypt/live/$lineage"
    [ -d "$dir" ] && continue
    mkdir -p "$dir"
    base="${lineage%-0001}"
    openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
        -keyout "$dir/privkey.pem" -out "$dir/fullchain.pem" \
        -subj "/CN=$base" -addext "subjectAltName=DNS:$base" >/dev/null 2>&1
    chmod 0644 "$dir/fullchain.pem"; chmod 0600 "$dir/privkey.pem"
done

# acme-dns's registration file exists but is empty: every name starts unregistered, so the
# Register button has something to do, exactly like a fresh host (install.sh: 0700 dir, 0600 file).
install -d -o root -g root -m 0700 /etc/letsencrypt/acme-dns
if [ ! -f /etc/letsencrypt/acme-dns/registrations.json ]; then
    printf '{}\n' > /etc/letsencrypt/acme-dns/registrations.json
    chmod 0600 /etc/letsencrypt/acme-dns/registrations.json
fi

install -d -m 0755 /var/www/certbot /var/log/nginx
ln -sfn /etc/nginx/sites-available/planckly /etc/nginx/sites-enabled/planckly
rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-available/default

log "checking nginx"
nginx -t

# --- database -------------------------------------------------------------------------
log "waiting for postgres"
for i in $(seq 1 60); do
    PGPASSWORD=ncdev psql -h postgres -U postgres -d nginx_console -c 'select 1' >/dev/null 2>&1 \
        && break
    sleep 1
done

mkdir -p /etc/nginx-console
cat > "$CONFIG" <<EOF
{
  "host_id": "$HOST_ID",
  "hosts": ["api01", "api02"],
  "base_url": "http://127.0.0.1:$([ "$HOST_ID" = api01 ] && echo 9101 || echo 9102)",
  "listen": "$LISTEN",
  "helper": "/usr/local/sbin/nginx-add-proxy",
  "upstream_hosts": [
    {"label": "localhost (this host)", "value": "localhost"},
    {"label": "api01", "value": "172.30.50.11"},
    {"label": "api02", "value": "172.30.50.12"}
  ],
  "allowed_suffixes": ["planckly.com"],
  "display_timezone": "Europe/London",
  "deny_ports": [22, 25, 5432, 5433, 9100],
  "snapshot_interval_s": 120,
  "apply_timeout_s": 300,
  "preview_timeout_s": 60
}
EOF
chmod 0644 "$CONFIG"
printf '%s' "$SECRET_KEY" > /etc/nginx-console/secret.key
chmod 0640 /etc/nginx-console/secret.key
chgrp nginxadmin /etc/nginx-console/secret.key /etc/nginx-console
echo "$DATABASE_URL" > /etc/nginx-console/database_url
chmod 0640 /etc/nginx-console/database_url; chgrp nginxadmin /etc/nginx-console/database_url

export NGINX_CONSOLE_CONFIG="$CONFIG"
export PYTHONPATH=/opt/nginx-console/vendor:/opt/nginx-console/src
export NGINX_CONSOLE_MIGRATIONS=/opt/nginx-console/migrations
export DATABASE_URL

log "migrating"
/usr/bin/python3 -m nginx_console migrate

# --- one login for both hosts ---------------------------------------------------------
log "seeding the test login"
/usr/bin/python3 /opt/nginx-console/dev/hosts/seed.py

# --- run ------------------------------------------------------------------------------
log "starting nginx"
nginx

log "starting the console on $LISTEN as nginxadmin"
exec setpriv --reuid=nginxadmin --regid=nginxadmin --init-groups \
    env NGINX_CONSOLE_CONFIG="$CONFIG" \
        PYTHONPATH=/opt/nginx-console/vendor:/opt/nginx-console/src \
        NAP_ACME_REGISTER="${NAP_ACME_REGISTER:-http://acmedns:8053/register}" \
        NAP_DIG=/usr/local/bin/dig \
    /usr/bin/python3 -m nginx_console serve
