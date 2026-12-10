#!/usr/bin/env bash
# Single-host DEVELOPMENT install (no Postgres bundled). Run as root from a git checkout:
#
#     deploy/dev-install.sh --suffix example.com
#     deploy/dev-install.sh --suffix example.com --db-url 'postgresql://user:pw@db:5432/nginx_console'
#     deploy/dev-install.sh --suffix example.com --no-db          # connect in the browser (/setup)
#
# It installs only what the console runs: src/, vendor/ (Python deps), script/, migrations/,
# the helper, certbot's acme-dns auth hook and its (empty) registrations file, the helper's
# sudoers entry, the admin wrapper and one systemd unit. It does NOT install a database, a
# backup timer, the legacy CLI or any test/development tree.
#
# The database URL can be given here (hidden prompt or --db-url) or left out: the console then
# starts and shows /setup, where you paste it. The URL is tested and migrations run before it is
# saved; a failed attempt changes nothing. A re-run keeps the URL/config and reuses vendor/ unless
# requirements.in or the Python version changed (--reinstall-deps forces pip).
set -euo pipefail

PREFIX=/opt/nginx-console
ETC=/etc/nginx-console
SERVICE_USER=nginxadmin
PORT=9100
LISTEN=""
HOST_ID=""
BASE_URL=""
SUFFIXES=()
DB_URL=""
NO_DB=0
SYSTEMD=1
REINSTALL_DEPS=0
ADMIN=admin
SETUP_TOKEN=""

die() { echo "dev-install: $*" >&2; exit 1; }
say() { echo "dev-install: $*"; }

usage() {
    sed -n '2,18p' "${BASH_SOURCE[0]}"
}

while (($#)); do
    case $1 in
        --suffix) SUFFIXES+=("${2:?--suffix needs a value}"); shift ;;
        --db-url) DB_URL=${2:?--db-url needs a value}; shift ;;
        --no-db) NO_DB=1 ;;
        --host-id) HOST_ID=${2:?--host-id needs a value}; shift ;;
        --base-url) BASE_URL=${2:?--base-url needs a value}; shift ;;
        --listen) LISTEN=${2:?--listen needs a value}; shift ;;
        --port) PORT=${2:?--port needs a value}; shift ;;
        --admin) ADMIN=${2:?--admin needs a value}; shift ;;
        --no-systemd) SYSTEMD=0 ;;
        --reinstall-deps) REINSTALL_DEPS=1 ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option $1 (try --help)" ;;
    esac
    shift
done

[[ ${EUID} -eq 0 ]] || die "run as root"
REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
[[ -f ${REPO}/src/nginx_console/app.py && -f ${REPO}/deploy/sudoers ]] || \
    die "run this from a checkout of the repository"

# --- what the host must already have ---------------------------------------------------------
command -v python3 >/dev/null || die "python3 is required"
command -v nginx >/dev/null || die "nginx is required (this installs the console, not nginx)"
command -v visudo >/dev/null || die "sudo is required (for visudo)"
command -v curl >/dev/null || die "curl is required"
command -v openssl >/dev/null || die "openssl is required"
python3 - <<'PY' || die "Python 3.10 or newer is required"
import sys
sys.exit(0 if sys.version_info >= (3, 10) else 1)
PY
nginx -t >/dev/null 2>&1 || {
    nginx -t || true
    die "nginx -t fails on this host; fix nginx before installing the console"
}
if ((SYSTEMD)) && [[ ! -d /run/systemd/system ]]; then
    die "systemd is not running here — pass --no-systemd (containers/CI only)"
fi
command -v certbot >/dev/null || say "WARNING: certbot is not installed; issuing certificates will fail"
command -v dig >/dev/null || say "WARNING: dig is not installed; the DNS check will fail"

if [[ -z ${HOST_ID} ]]; then
    HOST_ID=$(hostname -s 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9.-')
    [[ -n ${HOST_ID} ]] || HOST_ID=dev
fi
IP=$(hostname -I 2>/dev/null | awk '{print $1}' || true)
[[ -n ${LISTEN} ]] || LISTEN="127.0.0.1:${PORT}"
if [[ -z ${BASE_URL} ]]; then
    case ${LISTEN} in
        0.0.0.0*|\[::\]*) BASE_URL="http://${IP:-127.0.0.1}:${PORT}" ;;
        *) BASE_URL="http://127.0.0.1:${PORT}" ;;
    esac
fi
BASE_URL=${BASE_URL%/}

# A production host has config.json but no setup marker: refuse rather than loosen its permissions.
if [[ -f ${ETC}/config.json && ! -f ${ETC}/setup_allowed ]]; then
    die "${ETC}/config.json exists and this is not a dev install — use deploy/install.sh for it"
fi

# --- the map the generated vhost needs ---------------------------------------------------------
# New sites are rendered with `Connection $connection_upgrade`; if this host has no map yet, every
# add fails with "no $connection_upgrade map anywhere under /etc/nginx". Put one at http level.
if ! python3 - <<'PY'
import os
import re
import sys

pattern = re.compile(r"map\s+\S+\s+\$connection_upgrade\s*\{")
for root, _dirs, files in os.walk("/etc/nginx"):
    for name in files:
        path = os.path.join(root, name)
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                # Comments do not define a map; strip them before looking.
                text = "\n".join(line.split("#", 1)[0] for line in handle)
        except OSError:
            continue
        if pattern.search(text):
            sys.exit(0)
sys.exit(1)
PY
then
    say "adding the \$connection_upgrade map in /etc/nginx/conf.d (generated vhosts use it)"
    install -d -o root -g root -m 0755 /etc/nginx/conf.d
    cat > /etc/nginx/conf.d/nginx-console-upgrade.conf <<'EOF'
# Added by nginx-console dev-install: the console's generated vhosts use this map.
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}
EOF
    chmod 0644 /etc/nginx/conf.d/nginx-console-upgrade.conf
    if ! nginx -t >/dev/null 2>&1; then
        rm -f /etc/nginx/conf.d/nginx-console-upgrade.conf
        nginx -t || true
        die "could not add the connection_upgrade map; is /etc/nginx/conf.d included in nginx.conf?"
    fi
    if command -v systemctl >/dev/null && systemctl is-active --quiet nginx; then
        systemctl reload nginx
    else
        nginx -s reload 2>/dev/null || true
    fi
fi

# --- database URL: prompt, flag, or --no-db ---------------------------------------------------
if ((NO_DB)) && [[ -n ${DB_URL} ]]; then
    die "use either --db-url or --no-db, not both"
fi
DB_FROM_FILE=0
if [[ -z ${DB_URL} && -s ${ETC}/database_url ]]; then
    DB_URL=$(cat "${ETC}/database_url")
    DB_FROM_FILE=1
    say "keeping the configured database URL (pass --db-url to replace it)"
fi
if [[ -z ${DB_URL} ]] && ((NO_DB == 0)); then
    if [[ -t 0 ]]; then
        printf 'PostgreSQL URL (leave blank to connect later on /setup): '
        read -rs DB_URL || true
        echo
    else
        die "pass --db-url URL, or --no-db to connect in the browser"
    fi
fi
if [[ -n ${DB_URL} ]]; then
    case ${DB_URL} in
        postgresql://*|postgres://*) ;;
        *) die "the database URL must start with postgresql://" ;;
    esac
else
    say "no database URL given: the console will start in setup mode"
fi
HAVE_DB=0
[[ -n ${DB_URL} ]] && HAVE_DB=1

# --- domain suffixes --------------------------------------------------------------------------
if ((${#SUFFIXES[@]} == 0)); then
    if [[ -t 0 ]]; then
        read -rp "Domain suffix this console may manage (e.g. example.com): " suffix || true
        [[ -n ${suffix:-} ]] && SUFFIXES+=("${suffix}")
    fi
fi
((${#SUFFIXES[@]} > 0)) || die "pass --suffix example.com (repeat it for more than one suffix)"

# --- Python dependencies (not a venv: the unit uses vendor/ + system python3) -----------------
# Skip pip when the requirements and the interpreter/arch are unchanged. A stamp records both,
# so a Python upgrade or an edited requirements.in reinstalls; --reinstall-deps forces it.
install -d -o root -g root -m 0755 "${PREFIX}"
REQ_STAMP="${PREFIX}/.vendor-requirements"
PY_ID=$(python3 -c 'import platform, sys; print("cp%d%d-%s-%s" % (
    sys.version_info[0], sys.version_info[1], platform.machine(), platform.system()))')
REQ_HASH=$(sha256sum "${REPO}/deploy/requirements.in" | awk '{print $1}')
if ((REINSTALL_DEPS == 0)) && [[ -d ${PREFIX}/vendor && -f ${REQ_STAMP} ]] \
   && [[ $(cat "${REQ_STAMP}") == "${REQ_HASH} ${PY_ID}" ]]; then
    say "Python dependencies already installed (${PY_ID}; --reinstall-deps to force)"
else
    if ! python3 -m pip --version >/dev/null 2>&1; then
        if command -v apt-get >/dev/null; then
            say "python3-pip is missing; installing it with apt-get"
            DEBIAN_FRONTEND=noninteractive apt-get update -qq
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-pip
        else
            die "python3-pip is required (or install the wheels into ${PREFIX}/vendor yourself)"
        fi
    fi
    say "installing pinned Python dependencies into ${PREFIX}/vendor"
    PIP_ROOT_USER_ACTION=ignore python3 -m pip install --quiet \
        --disable-pip-version-check --upgrade --target "${PREFIX}/vendor" \
        -r "${REPO}/deploy/requirements.in"
    printf '%s %s\n' "${REQ_HASH}" "${PY_ID}" > "${REQ_STAMP}"
fi

# --- the code tree (only what runs) -----------------------------------------------------------
rm -rf "${PREFIX}/src" "${PREFIX}/script" "${PREFIX}/migrations"
cp -a "${REPO}/src" "${PREFIX}/src"
cp -a "${REPO}/script" "${PREFIX}/script"
cp -a "${REPO}/migrations" "${PREFIX}/migrations"
find "${PREFIX}/src" -name '__pycache__' -type d -prune -exec rm -rf {} +
if git -C "${REPO}" rev-parse --short HEAD >/dev/null 2>&1; then
    git -C "${REPO}" rev-parse --short HEAD > "${PREFIX}/VERSION"
else
    date -u +%Y%m%d-%H%M > "${PREFIX}/VERSION"
fi
chown -R root:root "${PREFIX}"
chmod -R go-w "${PREFIX}"
say "installed ${PREFIX} (src, vendor, script, migrations)"

# --- service user and the privileged seam ----------------------------------------------------
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    useradd -r -U -M -s /usr/sbin/nologin "${SERVICE_USER}"
    say "created service user ${SERVICE_USER}"
fi
install -o root -g root -m 0755 "${REPO}/script/nginx_add_proxy.py" \
    /usr/local/sbin/nginx-add-proxy
# Install beside it, then rename, so a certbot renewal running the old hook is not disturbed.
install -o root -g root -m 0755 "${REPO}/script/acme_dns_hook.py" \
    /usr/local/bin/acme-dns-hook.new
mv -f /usr/local/bin/acme-dns-hook.new /usr/local/bin/acme-dns-hook
install -d -o root -g root -m 0700 /etc/letsencrypt/acme-dns
if [[ ! -f /etc/letsencrypt/acme-dns/registrations.json ]]; then
    printf '{}\n' > /etc/letsencrypt/acme-dns/registrations.json
    chmod 0600 /etc/letsencrypt/acme-dns/registrations.json
fi
install -o root -g root -m 0755 "${REPO}/deploy/nginx-console-admin" \
    /usr/local/sbin/nginx-console-admin
visudo -cf "${REPO}/deploy/sudoers" >/dev/null || die "deploy/sudoers does not parse"
install -o root -g root -m 0440 "${REPO}/deploy/sudoers" /etc/sudoers.d/nginx-console

# --- configuration and the two secrets --------------------------------------------------------
# 0770/0660 so the service can write database_url from /setup; secret.key stays 0600 root and
# reaches the service through systemd's LoadCredential.
install -d -o root -g "${SERVICE_USER}" -m 0770 "${ETC}"
if [[ ! -f ${ETC}/config.json ]]; then
    TZ=$(timedatectl show -p Timezone --value 2>/dev/null || echo UTC)
    SUFFIX_CSV=$(IFS=,; echo "${SUFFIXES[*]}")
    python3 - "${ETC}/config.json" "${HOST_ID}" "${BASE_URL}" "${LISTEN}" "${SUFFIX_CSV}" \
        "${TZ}" "${IP}" "${PORT}" <<'PY'
import json
import sys

path, host_id, base_url, listen, suffixes, tz, ip, port = sys.argv[1:]
upstreams = [{"label": "localhost (this host)", "value": "localhost"}]
if ip and ip not in ("127.0.0.1", "::1"):
    upstreams.append({"label": "%s (this host)" % ip, "value": ip})
deny = sorted({22, 25, 5432, 5433, 9100, int(port)})
data = {
    "host_id": host_id,
    "hosts": [host_id],
    "base_url": base_url,
    "listen": listen,
    "helper": "/usr/local/sbin/nginx-add-proxy",
    "upstream_hosts": upstreams,
    "allowed_suffixes": [item.strip().lower().lstrip(".") for item in suffixes.split(",") if item.strip()],
    "deny_ports": deny,
    "display_timezone": tz or "UTC",
    "snapshot_interval_s": 300,
    "apply_timeout_s": 900,
    "preview_timeout_s": 60,
}
with open(path, "w", encoding="utf-8") as handle:
    handle.write(json.dumps(data, indent=2) + "\n")
PY
    chown root:"${SERVICE_USER}" "${ETC}/config.json"
    chmod 0640 "${ETC}/config.json"
    say "wrote ${ETC}/config.json (host_id ${HOST_ID}, suffix ${SUFFIX_CSV})"
else
    say "keeping existing ${ETC}/config.json (flags for host id/url/suffix were not applied)"
fi
if [[ ! -s ${ETC}/secret.key ]]; then
    python3 - "${ETC}/secret.key" <<'PY'
import base64
import os
import sys
with open(sys.argv[1], "w", encoding="utf-8") as handle:
    handle.write(base64.urlsafe_b64encode(os.urandom(32)).decode() + "\n")
PY
    chown root:root "${ETC}/secret.key"
    chmod 0600 "${ETC}/secret.key"
    say "generated ${ETC}/secret.key (do not lose it: it decrypts the TOTP secrets)"
fi
if [[ ! -f ${ETC}/setup_allowed ]]; then
    printf 'development installer: /setup is allowed\n' > "${ETC}/setup_allowed"
    chown root:"${SERVICE_USER}" "${ETC}/setup_allowed"
    chmod 0640 "${ETC}/setup_allowed"
fi
if [[ ! -s ${ETC}/setup_token ]]; then
    SETUP_TOKEN=$(openssl rand -hex 24)
    printf '%s\n' "${SETUP_TOKEN}" > "${ETC}/setup_token"
    chown root:"${SERVICE_USER}" "${ETC}/setup_token"
    chmod 0640 "${ETC}/setup_token"
fi
SETUP_TOKEN=${SETUP_TOKEN:-$(cat "${ETC}/setup_token" 2>/dev/null || true)}

# Validate a newly supplied URL with the app's own driver before writing it anywhere. A URL that
# was already configured is kept as-is: a transient outage must not erase it during an upgrade.
if [[ -n ${DB_URL} && ${DB_FROM_FILE} -eq 0 ]]; then
    PYTHONPATH="${PREFIX}/vendor" python3 - "${DB_URL}" <<'PY' || die "the database URL does not connect"
import sys

import psycopg

try:
    with psycopg.connect(sys.argv[1], connect_timeout=10):
        pass
except Exception as exc:  # noqa: BLE001
    print("dev-install: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
    sys.exit(1)
PY
fi
if ((HAVE_DB)); then
    if [[ ${DB_FROM_FILE} -eq 0 ]]; then
        printf '%s\n' "${DB_URL}" > "${ETC}/database_url"
    fi
else
    : > "${ETC}/database_url"
fi
chown root:"${SERVICE_USER}" "${ETC}/database_url"
chmod 0660 "${ETC}/database_url"

# --- unit: the production unit, minus the production documentation path -----------------------
if ((SYSTEMD)); then
    sed '/^Documentation=/d' "${REPO}/deploy/nginx-console.service" \
        > /etc/systemd/system/nginx-console.service
    chown root:root /etc/systemd/system/nginx-console.service
    chmod 0644 /etc/systemd/system/nginx-console.service
fi

# --- migrations, before the service is expected to sign anyone in ----------------------------
ADMIN_CMD=(env NGINX_CONSOLE_CONFIG="${ETC}/config.json" /usr/local/sbin/nginx-console-admin)
INVITE=""
DB_OK=0
if ((HAVE_DB)); then
    say "applying database migrations"
    if "${ADMIN_CMD[@]}" migrate; then
        DB_OK=1
    elif [[ ${DB_FROM_FILE} -eq 1 ]]; then
        say "WARNING: could not migrate the configured database (is it up?); starting anyway"
    else
        die "migrations failed; the connection works but the role may lack rights"
    fi
fi

# --- start it ---------------------------------------------------------------------------------
if ((SYSTEMD)); then
    systemctl daemon-reload
    systemctl enable nginx-console >/dev/null 2>&1 || true
    systemctl restart nginx-console
else
    say "starting in the background (--no-systemd); log: /var/log/nginx-console.log"
    pkill -f 'nginx_console serve' 2>/dev/null || true
    ( cd "${PREFIX}" && \
      PYTHONPATH="${PREFIX}/vendor:${PREFIX}/src" NGINX_CONSOLE_CONFIG="${ETC}/config.json" \
      nohup /usr/bin/python3 -m nginx_console serve >>/var/log/nginx-console.log 2>&1 & \
      echo $! > /run/nginx-console.pid )
fi

CHECK_URL="${BASE_URL}"
if ((HAVE_DB)); then
    CHECK_URL="${BASE_URL}/login"
else
    CHECK_URL="${BASE_URL}/setup?token=${SETUP_TOKEN}"
fi
READY=0
for _ in $(seq 1 40); do
    if curl -fsS -o /dev/null --max-time 2 "${CHECK_URL}" 2>/dev/null; then
        READY=1
        break
    fi
    sleep 1
done
if ((READY == 0)); then
    say "WARNING: no answer on ${CHECK_URL}"
    if ((SYSTEMD)); then
        say "check: journalctl -u nginx-console -n 50 --no-pager"
    else
        say "check: tail -50 /var/log/nginx-console.log"
    fi
fi

if ((HAVE_DB && DB_OK)); then
    if "${ADMIN_CMD[@]}" list 2>/dev/null | awk 'NR > 1 {print $1}' | grep -qx "${ADMIN}"; then
        say "user ${ADMIN} already exists; not resetting it"
    else
        INVITE=$("${ADMIN_CMD[@]}" invite "${ADMIN}" --role admin --base-url "${BASE_URL}") || \
            die "could not create the first admin"
    fi
fi

cat <<EOF

dev-install: done ($(cat "${PREFIX}/VERSION" 2>/dev/null || echo dev))

  console:   ${BASE_URL}
  config:    ${ETC}/config.json
  code:      ${PREFIX}/src + ${PREFIX}/vendor
  helper:    /usr/local/sbin/nginx-add-proxy
  service:   systemctl status nginx-console

EOF
if ((HAVE_DB)); then
    if [[ -n ${INVITE} ]]; then
        echo "  first admin (one-time link, 24 h):"
        echo "      ${INVITE}"
        echo
    fi
    echo "  change the database later: ${BASE_URL}/setup (admin + TOTP)"
else
    cat <<EOF
  connect the database now (first run):
      ${BASE_URL}/setup?token=${SETUP_TOKEN}

  The page tests the URL, applies migrations and creates the first admin invite.
  Token file: ${ETC}/setup_token (printed above once).
EOF
fi
cat <<EOF

  If this console listens on 127.0.0.1 and you are remote, use a tunnel:
      ssh -L ${PORT}:127.0.0.1:${PORT} <you>@<this-host>

  To serve it on a hostname, set "base_url" in config.json, add an nginx vhost
  (see deploy/vhost-snippet.conf) and restart the service.
EOF
