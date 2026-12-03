#!/usr/bin/env bash
#
# nginx-add-proxy — manage TLS reverse-proxy vhosts on the planckly API hosts.
#
# Why this exists: the Nginx UI "Add Site" form is a general nginx editor, which
# is heavy for the one thing we do most — publish a container port behind a
# domain. A proxy vhost is boilerplate plus a certbot run; this script does that
# reproducibly, with an nginx -t gate and automatic rollback.
#
# It does NOT take over certificate renewal. Certs are issued through the
# existing acme-dns DNS-01 hook and stay owned by certbot (with renew_hook).
#
# Install:  install -m 0755 nginx-add-proxy.sh /usr/local/sbin/nginx-add-proxy
# Docs:     planckly-nginx-ui/ADD-PROXY.md

set -euo pipefail

SITES_AVAIL=/etc/nginx/sites-available
SITES_ENABLED=/etc/nginx/sites-enabled
REG_FILE=/etc/letsencrypt/acme-dns/registrations.json
ACME_HOOK=/usr/local/bin/acme-dns-hook
NGINX_BIN=/usr/sbin/nginx
LB_IP=209.150.154.226
WORK_DIR=/root/nginx-add-proxy

usage() {
    cat <<'EOF'
nginx-add-proxy — TLS reverse-proxy vhosts for planckly hosts

  prepare <domain>                 Register the domain with acme-dns and print the
                                   CNAME to create at one.com. Run once, on one host.

  add <domain> <port> [options]    Issue or reuse a certificate, write the vhost,
                                   nginx -t, reload, then verify over loopback.
    --host <addr>        upstream address       (default 127.0.0.1)
    --max-body <size>    client_max_body_size   (default 64m)
    --dry-run            print what would happen, change nothing

  list                             Managed vhosts: domain, upstream, cert expiry
  remove <domain> [--purge-cert]   Disable + archive the vhost, reload.
                                   --purge-cert also deletes the certbot lineage
  test                             nginx -t only

Examples
  nginx-add-proxy prepare app.planckly.com
  # create the printed CNAME at one.com, wait for it, then on EACH host:
  nginx-add-proxy add app.planckly.com 8080
  nginx-add-proxy list

Notes
  * Point the domain's A record at the load balancer (209.150.154.226). The LB is
    TLS-passthrough, so it needs no per-hostname configuration.
  * Run 'add' on BOTH hosts: the LB balances between them and each terminates
    TLS with its own copy of the certificate.
  * Managed files carry a marker comment. Hand-written site files (including the
    shared 'planckly' file) are never listed or removed by this tool.
EOF
}

die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
info() { printf '==> %s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }

valid_domain() {
    [[ "$1" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$ ]]
}

valid_port() {
    [[ "$1" =~ ^[0-9]+$ ]] && [ "$1" -ge 1 ] && [ "$1" -le 65535 ]
}

require_root() { [ "$(id -u)" -eq 0 ] || die "must run as root"; }

require_map() {
    grep -rqs 'connection_upgrade' /etc/nginx \
        || die 'no $connection_upgrade map in /etc/nginx — add it before using this tool'
}

# Echo "cert|key" when a local lineage already covers the domain.
cert_for() {
    local d=$1 f
    shopt -s nullglob
    for f in /etc/letsencrypt/live/*/fullchain.pem; do
        if openssl x509 -in "$f" -noout -checkhost "$d" 2>/dev/null | grep -q 'does match'; then
            printf '%s|%s\n' "$f" "${f%fullchain.pem}privkey.pem"
            shopt -u nullglob
            return 0
        fi
    done
    shopt -u nullglob
    return 1
}

render_vhost() {
    local domain=$1 uhost=$2 port=$3 body=$4 cert=$5 key=$6
    sed -e "s|__DOMAIN__|$domain|g" \
        -e "s|__UPHOST__|$uhost|g" \
        -e "s|__PORT__|$port|g" \
        -e "s|__BODY__|$body|g" \
        -e "s|__CERT__|$cert|g" \
        -e "s|__KEY__|$key|g" <<'TPL'
# managed-by: nginx-add-proxy
# __DOMAIN__ -> __UPHOST__:__PORT__
# Generated file. Re-run the tool rather than editing by hand.
server {
    listen 443 ssl;
    server_name __DOMAIN__;

    ssl_certificate     __CERT__;
    ssl_certificate_key __KEY__;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    server_tokens off;
    client_max_body_size __BODY__;
    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {
        proxy_pass http://__UPHOST__:__PORT__;
        proxy_http_version 1.1;

        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection $connection_upgrade;

        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
TPL
}

cmd_prepare() {
    local domain=${1:-}
    [ -n "$domain" ] || die 'usage: nginx-add-proxy prepare <domain>'
    valid_domain "$domain" || die "not a valid domain: $domain"
    [ -f "$REG_FILE" ] || die "missing $REG_FILE"

    if python3 - "$domain" "$REG_FILE" <<'PY'
import json, sys
data = json.load(open(sys.argv[2]))
sys.exit(0 if sys.argv[1] in data else 1)
PY
    then
        info "$domain is already registered with acme-dns"
    else
        mkdir -p "$WORK_DIR"
        cp -a "$REG_FILE" "$REG_FILE.bak-$(date +%Y%m%d%H%M%S)"
        local reg_tmp; reg_tmp=$(mktemp)
        info "registering $domain with acme-dns"
        curl -fsS -X POST https://auth.acme-dns.io/register -o "$reg_tmp" \
            || { rm -f "$reg_tmp"; die 'acme-dns registration failed'; }
        python3 - "$domain" "$REG_FILE" "$reg_tmp" <<'PY'
import json, sys
domain, path, newpath = sys.argv[1], sys.argv[2], sys.argv[3]
data = json.load(open(path))
data[domain] = json.load(open(newpath))
json.dump(data, open(path, "w"), indent=2)
print("registrations now:", len(data))
PY
        chmod 600 "$REG_FILE"
        rm -f "$reg_tmp"
    fi

    local full
    full=$(python3 - "$domain" "$REG_FILE" <<'PY'
import json, sys
print(json.load(open(sys.argv[2]))[sys.argv[1]]["fulldomain"])
PY
)

    cat <<EOF

Create this record at one.com, zone planckly.com:

    Type:   CNAME
    Name:   _acme-challenge.${domain}
    Value:  ${full}

Also make sure /etc/letsencrypt/acme-dns/registrations.json on the OTHER host
contains "${domain}", and that the domain's A record points at ${LB_IP}.

Verify before issuing:
    dig +short CNAME _acme-challenge.${domain}

Then run this on EACH host:
    nginx-add-proxy add ${domain} <port>
EOF
}

cmd_add() {
    local domain=${1:-} port=${2:-} uhost=127.0.0.1 body=64m dry=0
    [ -n "$domain" ] && [ -n "$port" ] || die 'usage: nginx-add-proxy add <domain> <port> [options]'
    shift 2
    while [ $# -gt 0 ]; do
        case "$1" in
            --host)     uhost=${2:?--host needs a value}; shift 2 ;;
            --max-body) body=${2:?--max-body needs a value}; shift 2 ;;
            --dry-run)  dry=1; shift ;;
            *) die "unknown option: $1" ;;
        esac
    done
    valid_domain "$domain" || die "not a valid domain: $domain"
    valid_port "$port"   || die "not a valid port: $port"

    local target="$SITES_AVAIL/$domain.conf"
    [ -e "$target" ] && die "vhost already exists: $target"
    require_map

    local pair cert key
    if pair=$(cert_for "$domain"); then
        info "reusing existing certificate for $domain"
    else
        if [ "$dry" -eq 1 ]; then
            info "[dry-run] no cert covers $domain; would run certbot -d $domain"
            pair="/etc/letsencrypt/live/$domain/fullchain.pem|/etc/letsencrypt/live/$domain/privkey.pem"
        else
            info "no certificate covers $domain — issuing via acme-dns"
            certbot certonly --manual --preferred-challenges dns \
                --manual-auth-hook "$ACME_HOOK" \
                --deploy-hook 'systemctl reload nginx' \
                --non-interactive \
                -d "$domain" --cert-name "$domain" \
                || die "certbot failed — is _acme-challenge.$domain a live CNAME to acme-dns?"
            pair=$(cert_for "$domain") || die "certificate issued but not found for $domain"
        fi
    fi
    cert=${pair%%|*}
    key=${pair##*|}

    if [ "$dry" -eq 1 ]; then
        info "[dry-run] would write $target  ($domain -> $uhost:$port, cert $cert)"
        info "[dry-run] would run: nginx -t && systemctl reload nginx"
        return 0
    fi

    mkdir -p "$WORK_DIR"
    local tmp; tmp=$(mktemp)
    render_vhost "$domain" "$uhost" "$port" "$body" "$cert" "$key" > "$tmp"
    install -m 0644 "$tmp" "$target"
    rm -f "$tmp"
    ln -sfn "$target" "$SITES_ENABLED/$domain.conf"
    info "wrote $target  ($domain -> $uhost:$port)"

    if ! "$NGINX_BIN" -t; then
        warn "nginx -t rejected the new vhost — rolling back"
        rm -f "$SITES_ENABLED/$domain.conf"
        mv "$target" "$WORK_DIR/failed-$(date +%Y%m%d%H%M%S)-$domain.conf"
        "$NGINX_BIN" -t || warn "nginx -t still failing — inspect /etc/nginx before reloading"
        die "rolled back; the failed file is in $WORK_DIR"
    fi

    systemctl reload nginx
    info "reloaded nginx"

    local code
    code=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 8 \
        --resolve "$domain:443:127.0.0.1" "https://$domain/" 2>/dev/null || echo 000)
    case "$code" in
        000) warn "no response on loopback for https://$domain/ — check the upstream is listening on $uhost:$port" ;;
        *)   info "loopback check: https://$domain/ -> $code" ;;
    esac

    if [ "$code" = "000" ]; then
        local upstat
        upstat=$(ss -ltn 2>/dev/null | grep -c ":$port " || true)
        [ "${upstat:-0}" -gt 0 ] || warn "nothing is listening on port $port on this host"
    fi

    cat <<EOF

Done on $(hostname). Remember:
  * run the same command on the other API host
  * DNS: $domain -> ${LB_IP}
  * verify from outside:  curl -sI https://$domain/
EOF
}

cmd_list() {
    local f domain upstream cert exp days
    printf '%-34s %-26s %-8s %s\n' DOMAIN UPSTREAM EXPIRES DAYS-LEFT
    shopt -s nullglob
    for f in "$SITES_AVAIL"/*.conf; do
        grep -qF 'managed-by: nginx-add-proxy' "$f" || continue
        domain=$(awk '/^[[:space:]]*server_name /{gsub(/;/,"",$2); print $2; exit}' "$f")
        upstream=$(awk '/^[[:space:]]*proxy_pass /{gsub(/;/,"",$2); print $2; exit}' "$f")
        cert=$(awk '/^[[:space:]]*ssl_certificate /{print $2; exit}' "$f")
        if [ -n "${cert:-}" ] && [ -f "$cert" ]; then
            exp=$(openssl x509 -in "$cert" -noout -enddate 2>/dev/null | cut -d= -f2)
            days=$(( ( $(date -d "$exp" +%s 2>/dev/null || echo 0) - $(date +%s) ) / 86400 ))
            printf '%-34s %-26s %-8s %s\n' "$domain" "$upstream" "${exp%% *}" "$days"
        else
            printf '%-34s %-26s %-8s %s\n' "$domain" "$upstream" "?" "?"
        fi
    done
    shopt -u nullglob
}

cmd_remove() {
    local domain=${1:-} purge=0
    [ -n "$domain" ] || die 'usage: nginx-add-proxy remove <domain> [--purge-cert]'
    shift || true
    [ "${1:-}" = "--purge-cert" ] && purge=1
    valid_domain "$domain" || die "not a valid domain: $domain"

    local file="$SITES_AVAIL/$domain.conf"
    [ -f "$file" ] || die "no such vhost: $file"
    grep -qF 'managed-by: nginx-add-proxy' "$file" \
        || die "$file was not created by this tool — refusing to remove it"

    mkdir -p "$WORK_DIR"
    rm -f "$SITES_ENABLED/$domain.conf"
    mv "$file" "$WORK_DIR/removed-$(date +%Y%m%d%H%M%S)-$domain.conf"
    info "disabled and archived $domain"

    "$NGINX_BIN" -t || die "nginx -t failed after removal — restore from $WORK_DIR"
    systemctl reload nginx
    info "reloaded nginx"

    if [ "$purge" -eq 1 ]; then
        certbot delete --cert-name "$domain" --non-interactive \
            && info "deleted certificate lineage $domain"
    else
        info "certificate lineage kept (use --purge-cert to delete it)"
    fi
}

cmd_test() { "$NGINX_BIN" -t; }

main() {
    local cmd=${1:-}
    [ $# -gt 0 ] && shift || true
    case "$cmd" in
        prepare) require_root; cmd_prepare "$@" ;;
        add)     require_root; cmd_add "$@" ;;
        list)    cmd_list "$@" ;;
        remove)  require_root; cmd_remove "$@" ;;
        test)    require_root; cmd_test "$@" ;;
        ""|-h|--help|help) usage ;;
        *)       usage; exit 1 ;;
    esac
}

main "$@"
