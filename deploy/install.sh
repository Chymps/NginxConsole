#!/usr/bin/env bash
# Install (or redeploy) one nginx-console release on THIS host. Run as root on the host.
#
#     deploy/install.sh                       # newest tarball in the releases directory
#     deploy/install.sh /path/to/nginx-console-<version>.tar.gz
#     deploy/install.sh --no-restart <tarball>
#
# It refuses while a job is running (a restart would orphan the helper mid-apply), stages the
# new tree next to the old one, swaps, and keeps the previous tree at /opt/nginx-console.prev
# for a one-line rollback. Configuration and secrets are created only when absent: a redeploy
# must never overwrite /etc/nginx-console.
set -euo pipefail

# --- paths ---------------------------------------------------------------------------------
# Every path this script writes, owns or changes. deploy/README-host.md must name exactly
# these; tests/deploy/test_readme_paths.py compares the two in both directions, so a path
# cannot be added here without being documented, or documented after it stopped being written.
NC_PATHS=(
    /opt/nginx-console
    /opt/nginx-console.prev
    /usr/local/sbin/nginx-add-proxy
    /usr/local/sbin/nginx-add-proxy-legacy
    /usr/local/sbin/nginx-rename-site
    /usr/local/bin/acme-dns-hook
    /etc/letsencrypt/acme-dns
    /etc/letsencrypt/acme-dns/registrations.json
    /etc/nginx-console
    /etc/nginx-console/config.json
    /etc/nginx-console/secret.key
    /etc/nginx-console/database_url
    /etc/sudoers.d/nginx-console
    /etc/systemd/system
    /etc/systemd/system/nginx-console.service
    /etc/systemd/system/nginx-console-backup.service
    /etc/systemd/system/nginx-console-backup.timer
    /root/work/nginx-console
    /root/work/nginx-console/README.md
    /root/work/nginx-console/backup.py
    /root/work/nginx-console/bin/nginx-console-admin
    /root/work/nginx-console/releases
    /root/work/nginx-console/backups
    /root/work/nginx-console/vhost-snippet.conf
    /run/nginx-add-proxy.lock
    /root/nginx-add-proxy
)
# Named in the README for orientation but not written by this script: the interpreter the
# units run, the vhost being cut over, the TLS material it references, and the optional
# endpoint overrides for the acme-dns hook.
NC_PATHS_CONTEXT=(
    /usr/bin/python3
    /etc/nginx
    /etc/letsencrypt
    /etc/letsencrypt/acme-dns/hook.json
    /etc/nginx/sites-available/nginx.planckly.com.conf
    /etc/letsencrypt/live/nginx.planckly.com/fullchain.pem
    /etc/letsencrypt/options-ssl-nginx.conf
)

TREE=/opt/nginx-console
STAGE=/opt/nginx-console.new
PREV=/opt/nginx-console.prev
ETC=/etc/nginx-console
ROOT_DIR=/root/work/nginx-console
SERVICE_USER=nginxadmin

die() { echo "install: $*" >&2; exit 1; }
say() { echo "install: $*"; }

[[ ${EUID} -eq 0 ]] || die "run as root"

RESTART=1
TARBALL=""
while (($#)); do
    case $1 in
        --no-restart) RESTART=0 ;;
        -h|--help) sed -n '2,12p' "${BASH_SOURCE[0]}"; exit 0 ;;
        -*) die "unknown option $1" ;;
        *) TARBALL=$1 ;;
    esac
    shift
done

if [[ -z ${TARBALL} ]]; then
    TARBALL=$(ls -1t "${ROOT_DIR}"/releases/nginx-console-*.tar.gz 2>/dev/null | head -n1 || true)
fi
[[ -n ${TARBALL} && -f ${TARBALL} ]] || die "no release tarball (pass one as an argument)"
say "release ${TARBALL}"

# --- stage ---------------------------------------------------------------------------------
rm -rf "${STAGE}"
install -d -o root -g root -m 0755 "${STAGE}"
tar -xzf "${TARBALL}" -C "${STAGE}" --strip-components=1
[[ -f ${STAGE}/src/nginx_console/__main__.py ]] || die "tarball has no src/nginx_console"
[[ -d ${STAGE}/vendor ]] || die "tarball has no vendor/"
[[ -f ${STAGE}/deploy/sudoers ]] || die "tarball has no deploy/sudoers"
[[ -f ${STAGE}/script/acme_dns_hook.py ]] || die "tarball has no script/acme_dns_hook.py"
say "staged into ${STAGE}"

# --- refuse mid-apply ----------------------------------------------------------------------
job_check() {
    PYTHONPATH="${STAGE}/vendor:${STAGE}/src" python3 - <<'PY'
import os
import sys

from nginx_console import db
from nginx_console.config import load

try:
    config = load(os.environ.get("NGINX_CONSOLE_CONFIG", "/etc/nginx-console/config.json"))
except Exception as exc:  # noqa: BLE001 - first install has no config yet
    print("install: no usable config (%s)" % exc, file=sys.stderr)
    sys.exit(1)

import psycopg

try:
    with psycopg.connect(config.database_url, connect_timeout=10,
                         options="-c search_path=%s" % db.SCHEMA) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM jobs WHERE status = 'running'")
            running = cur.fetchone()[0]
except Exception as exc:  # noqa: BLE001
    print("install: cannot read the job queue (%s)" % exc, file=sys.stderr)
    sys.exit(1)
sys.exit(3 if running else 0)
PY
}

set +e
job_check
JOB_RC=$?
set -e
case ${JOB_RC} in
    0) ;;
    3) rm -rf "${STAGE}"; die "a job is running on this host; redeploy when it has finished" ;;
    *) say "WARNING: could not check the job queue (see above); continuing" ;;
esac

# --- service user --------------------------------------------------------------------------
if ! id -u "${SERVICE_USER}" >/dev/null 2>&1; then
    useradd -r -U -M -s /usr/sbin/nologin "${SERVICE_USER}"
    say "created service user ${SERVICE_USER}"
fi

# --- swap the tree -------------------------------------------------------------------------
if [[ -d ${TREE} ]]; then
    rm -rf "${PREV}"
    mv "${TREE}" "${PREV}"
    say "previous tree kept at ${PREV}"
fi
mv "${STAGE}" "${TREE}"
python3 -m compileall -q "${TREE}/src" >/dev/null || die "byte-compile failed; tree left at ${TREE}"
chown -R root:root "${TREE}"
chmod -R go-w "${TREE}"
say "installed ${TREE}"

# --- the privileged seam -------------------------------------------------------------------
install -o root -g root -m 0755 "${TREE}/script/nginx_add_proxy.py" /usr/local/sbin/nginx-add-proxy
install -o root -g root -m 0755 "${TREE}/script/nginx_rename_site.py" /usr/local/sbin/nginx-rename-site
if [[ -f ${TREE}/script/nginx_add_proxy_legacy.sh ]]; then
    if [[ -f /usr/local/sbin/nginx-add-proxy-legacy ]]; then
        if ! cmp -s "${TREE}/script/nginx_add_proxy_legacy.sh" /usr/local/sbin/nginx-add-proxy-legacy; then
            say "WARNING: /usr/local/sbin/nginx-add-proxy-legacy differs from the bundled copy; left untouched"
        fi
    else
        install -o root -g root -m 0755 "${TREE}/script/nginx_add_proxy_legacy.sh" \
            /usr/local/sbin/nginx-add-proxy-legacy
    fi
fi
say "helper installed: /usr/local/sbin/nginx-add-proxy (and nginx-rename-site)"

# --- acme-dns: the certbot auth hook and its credentials -------------------------------------
# The hook ships with this release: /usr/local/bin/acme-dns-hook is the path every renewal conf
# records, including lineages that existed before the console, so replacing it keeps those
# renewing. A hook that differs is kept beside it first — an operator may have edited the old
# copy by hand.
HOOK=/usr/local/bin/acme-dns-hook
if [[ -f ${HOOK} ]] && ! cmp -s "${TREE}/script/acme_dns_hook.py" "${HOOK}"; then
    KEPT="${HOOK}.bak-$(date -u +%Y%m%d%H%M%S)"
    cp -a "${HOOK}" "${KEPT}"
    say "replacing ${HOOK}; the previous copy is kept as ${KEPT}"
fi
# Install beside it, then rename: a certbot renewal may be running the old hook right now, and
# rewriting an executing file fails with ETXTBSY while an atomic rename does not.
install -o root -g root -m 0755 "${TREE}/script/acme_dns_hook.py" "${HOOK}.new"
mv -f "${HOOK}.new" "${HOOK}"
# acme-dns cannot list or recover registrations, so an existing file is never touched.
install -d -o root -g root -m 0700 /etc/letsencrypt/acme-dns
if [[ ! -f /etc/letsencrypt/acme-dns/registrations.json ]]; then
    printf '{}\n' > /etc/letsencrypt/acme-dns/registrations.json
    chmod 0600 /etc/letsencrypt/acme-dns/registrations.json
    say "created an empty acme-dns registrations file — Register a name in the console to fill it"
else
    say "keeping the existing acme-dns registrations (never overwritten)"
fi
say "certbot auth hook installed: ${HOOK}"

# --- config and secrets (never overwritten) -------------------------------------------------
install -d -o root -g "${SERVICE_USER}" -m 0750 "${ETC}"
if [[ ! -f ${ETC}/config.json ]]; then
    install -o root -g "${SERVICE_USER}" -m 0640 "${TREE}/deploy/config.example.json" "${ETC}/config.json"
    say "created ${ETC}/config.json from the example — set \"host_id\" for this host"
fi
MISSING=0
for secret in secret.key database_url; do
    if [[ ! -f ${ETC}/${secret} ]]; then
        say "MISSING ${ETC}/${secret}"
        MISSING=1
    fi
done
if (( MISSING )); then
    say "the service cannot start without both secrets; see RUNBOOK.md §0"
fi

# --- sudoers --------------------------------------------------------------------------------
visudo -cf "${TREE}/deploy/sudoers" >/dev/null || die "deploy/sudoers does not parse"
install -o root -g root -m 0440 "${TREE}/deploy/sudoers" /etc/sudoers.d/nginx-console
say "sudoers installed (5 commands, see the file)"

# --- units -----------------------------------------------------------------------------------
install -o root -g root -m 0644 "${TREE}/deploy/nginx-console.service" /etc/systemd/system/
install -o root -g root -m 0644 "${TREE}/deploy/nginx-console-backup.service" /etc/systemd/system/
install -o root -g root -m 0644 "${TREE}/deploy/nginx-console-backup.timer" /etc/systemd/system/
systemctl daemon-reload
say "units installed"

# --- root-only tree: admin CLI, backup job, README, vhost snippet ----------------------------
install -d -o root -g root -m 0700 "${ROOT_DIR}"
install -d -o root -g root -m 0700 "${ROOT_DIR}/bin" "${ROOT_DIR}/releases" "${ROOT_DIR}/backups"
install -o root -g root -m 0700 "${TREE}/deploy/nginx-console-admin" "${ROOT_DIR}/bin/nginx-console-admin"
install -o root -g root -m 0700 "${TREE}/deploy/backup.py" "${ROOT_DIR}/backup.py"
install -o root -g root -m 0644 "${TREE}/deploy/README-host.md" "${ROOT_DIR}/README.md"
install -o root -g root -m 0644 "${TREE}/deploy/vhost-snippet.conf" "${ROOT_DIR}/vhost-snippet.conf"
say "admin CLI, backup job and README installed under ${ROOT_DIR}"

# --- database --------------------------------------------------------------------------------
if (( MISSING )); then
    say "skipping migrate (secrets missing)"
else
    "${ROOT_DIR}/bin/nginx-console-admin" migrate || die "migrate failed"
fi

# --- service ---------------------------------------------------------------------------------
systemctl enable --now nginx-console-backup.timer >/dev/null 2>&1 || \
    say "WARNING: could not enable nginx-console-backup.timer"
if (( RESTART )); then
    if (( MISSING )); then
        say "not starting the service: secrets missing"
    else
        systemctl enable nginx-console >/dev/null 2>&1 || true
        systemctl restart nginx-console
        for _ in 1 2 3 4 5 6 7 8 9 10; do
            if curl -fsS -o /dev/null --max-time 2 http://127.0.0.1:9100/login 2>/dev/null; then
                say "service is answering on 127.0.0.1:9100"
                break
            fi
            sleep 1
        done
        if ! curl -fsS -o /dev/null --max-time 2 http://127.0.0.1:9100/login 2>/dev/null; then
            say "WARNING: no answer on 127.0.0.1:9100 yet — journalctl -u nginx-console -n 50"
        fi
    fi
fi

say "done: $(basename "${TARBALL}")"
cat <<EOF

rollback (the previous tree is still on disk):
    systemctl stop nginx-console
    rm -rf ${TREE} && mv ${PREV} ${TREE}
    systemctl start nginx-console

unit status:   systemctl status nginx-console
logs:          journalctl -u nginx-console -n 50 --no-pager
the map:       ${ROOT_DIR}/README.md
EOF
