# Two hosts, as close to production as a container can get: real nginx, real sudo, real files,
# real separate processes — one shared Postgres, exactly like api01/api02.
#
# The console tree is built from the real release tarball (`deploy/bundle.sh`), on Ubuntu 22.04
# with Python 3.10 and the vendored wheels — the host's exact runtime, not the dev venv. So a
# 3.10-only import or a packaging mistake fails here instead of on api01/api02.
#
# Three things are stubbed, and only three, because they need a network the test has no business
# having: certbot (self-signed certs via openssl), dig (a shared "DNS provider" file) and
# systemctl (reloads nginx directly). Everything else is the production code path: the helper is
# root-owned and reached through sudo with deploy/sudoers, the console runs as nginxadmin, the
# config is /etc/nginx-console/config.json, and the site file is the real one from api-server01.
FROM ubuntu:22.04 AS bundle

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-pip ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Only what bundle.sh reads: the code, the helper, the lock and the migration runner's SQL.
WORKDIR /build
COPY src/ /build/src/
COPY script/ /build/script/
COPY deploy/ /build/deploy/
COPY migrations/ /build/migrations/
COPY reference/ /build/reference/
COPY NOTES.md /build/NOTES.md
RUN OUT_DIR=/out VERSION=rig bash deploy/bundle.sh

FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 nginx openssl sudo curl ca-certificates \
        postgresql-client dnsutils procps \
    && rm -rf /var/lib/apt/lists/*

# The release tarball, exactly as `deploy/install.sh` unpacks it on a host: src/, vendor/ (the
# cp310 wheels), migrations/, script/ and deploy/. No pip, no network, no dev venv.
COPY --from=bundle /out/nginx-console-rig.tar.gz /tmp/nginx-console.tar.gz
RUN mkdir -p /opt/nginx-console \
    && tar -xzf /tmp/nginx-console.tar.gz -C /opt/nginx-console --strip-components=1 \
    && rm /tmp/nginx-console.tar.gz \
    && test -f /opt/nginx-console/src/nginx_console/__main__.py \
    && test -d /opt/nginx-console/vendor/fastapi \
    && test -f /opt/nginx-console/migrations/0001_init.sql \
    && /usr/bin/python3 -c 'import sys; assert sys.version_info[:2] == (3, 10), sys.version'

# The privilege seam: one root-owned helper, the eight verbs in deploy/sudoers, and the service user.
RUN useradd -r -U -M -s /usr/sbin/nologin nginxadmin \
    && install -o root -g root -m 0755 /opt/nginx-console/script/nginx_add_proxy.py \
        /usr/local/sbin/nginx-add-proxy \
    && install -o root -g root -m 0755 /opt/nginx-console/script/nginx_rename_site.py \
        /usr/local/sbin/nginx-rename-site \
    && install -o root -g root -m 0440 /opt/nginx-console/deploy/sudoers \
        /etc/sudoers.d/nginx-console \
    && printf '%s\n' \
        '# test image only: the stubs need to be told where the fake acme-dns lives.' \
        'Defaults env_keep += "NAP_ACME_REGISTER"' >> /etc/sudoers.d/nginx-console \
    && chmod 0440 /etc/sudoers.d/nginx-console \
    && visudo -c -q

# The three stubs at the paths the helper already looks for, and certbot's auth hook taken from
# the release itself — the same file deploy/install.sh installs on a host, so the rig cannot pass
# with a hook nobody ships.
COPY dev/hosts/ /opt/nginx-console/dev/hosts/
RUN install -m 0755 /opt/nginx-console/dev/hosts/stubs/certbot /usr/local/bin/certbot \
    && install -m 0755 /opt/nginx-console/dev/hosts/stubs/dig /usr/local/bin/dig \
    && install -m 0755 /opt/nginx-console/dev/hosts/stubs/systemctl /usr/local/bin/systemctl \
    && install -o root -g root -m 0755 /opt/nginx-console/script/acme_dns_hook.py \
        /usr/local/bin/acme-dns-hook

# A dhparam once, at build time: nginx refuses to start without it and generating 2048 bits per
# container start would make the first minute of every test look like a hang.
RUN mkdir -p /etc/letsencrypt && openssl dhparam -out /etc/letsencrypt/ssl-dhparams.pem 2048 \
    && printf '%s\n' \
        'ssl_session_timeout 1d;' \
        'ssl_session_cache shared:le_nginx_SSL:10m;' \
        'ssl_session_tickets off;' \
        'ssl_protocols TLSv1.2 TLSv1.3;' \
        'ssl_prefer_server_ciphers off;' \
        > /etc/letsencrypt/options-ssl-nginx.conf

# The production file, verbatim: hand-written, no managed header (REVIEW 1.8).
COPY dev/hosts/sites/planckly /etc/nginx/sites-available/planckly
COPY dev/hosts/entrypoint.sh /usr/local/sbin/host-entrypoint
RUN chmod 0755 /usr/local/sbin/host-entrypoint

EXPOSE 9100 80 443
ENTRYPOINT ["/usr/local/sbin/host-entrypoint"]
