# Two hosts, as close to production as a container can get: real nginx, real sudo, real files,
# real separate processes — one shared Postgres, exactly like api01/api02.
#
# Three things are stubbed, and only three, because they need a network the test has no business
# having: certbot (self-signed certs via openssl), dig (a shared "DNS provider" file) and
# systemctl (reloads nginx directly). Everything else is the production code path: the helper is
# root-owned and reached through sudo with deploy/sudoers, the console runs as nginxadmin, the
# config is /etc/nginx-console/config.json, and the site file is the real one from api-server01.
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip nginx openssl sudo curl ca-certificates \
        postgresql-client dnsutils procps \
    && rm -rf /var/lib/apt/lists/*

# The console's own tree, installed the way deploy/install.sh installs it.
COPY src/ /opt/nginx-console/src/
COPY migrations/ /opt/nginx-console/migrations/
COPY script/nginx_add_proxy.py /opt/nginx-console/script/nginx_add_proxy.py
COPY script/nginx_rename_site.py /opt/nginx-console/script/nginx_rename_site.py
COPY deploy/sudoers /opt/nginx-console/deploy/sudoers
COPY dev/hosts/ /opt/nginx-console/dev/hosts/

RUN python3 -m venv /opt/nginx-console/venv \
    && /opt/nginx-console/venv/bin/pip install --no-cache-dir --quiet \
        'fastapi==0.115.6' 'uvicorn==0.34.0' 'psycopg[binary,pool]==3.2.3' \
        'argon2-cffi==23.1.0' 'cryptography==44.0.0' 'Jinja2==3.1.5' \
        'python-multipart==0.0.20' 'pyotp==2.9.0' 'segno==1.6.6'

# The privilege seam: one root-owned helper, the six verbs in deploy/sudoers, and the service user.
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

# The three stubs, at the paths the helper already looks for.
COPY dev/hosts/stubs/ /opt/nginx-console/dev/hosts/stubs/
RUN install -m 0755 /opt/nginx-console/dev/hosts/stubs/certbot /usr/local/bin/certbot \
    && install -m 0755 /opt/nginx-console/dev/hosts/stubs/dig /usr/local/bin/dig \
    && install -m 0755 /opt/nginx-console/dev/hosts/stubs/systemctl /usr/local/bin/systemctl \
    && install -m 0755 /opt/nginx-console/dev/hosts/stubs/acme-dns-hook /usr/local/bin/acme-dns-hook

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

COPY dev/hosts/sites/planckly /etc/nginx/sites-available/planckly
COPY dev/hosts/entrypoint.sh /usr/local/sbin/host-entrypoint
RUN chmod 0755 /usr/local/sbin/host-entrypoint

EXPOSE 9100 80 443
ENTRYPOINT ["/usr/local/sbin/host-entrypoint"]
