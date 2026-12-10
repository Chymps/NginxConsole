# Testing without production

Three levels, cheapest first. The first proves the *code*; the second proves the *certificate*; the
third proves both without any network.

## 1. The dev harness — the whole flow, no certificate

`dev/devserver.py` runs the real console against a throwaway `/etc/nginx` and `/etc/letsencrypt`,
with `certbot`, `nginx`, `systemctl`, `openssl`, `curl` and `dig` replaced by `dev/stub.py`. Nothing
leaves the machine, nothing outside `dev/fake-root` is touched, and a "certificate" is a placeholder
file that appears in the right place.

The DNS answer is part of the harness: the `dig` stub first reads `dev/fake-root/cname.json` (an
explicit record, which always wins) and otherwise answers from `dev/fake-root/letsencrypt/acme-dns/
registrations.json`. So once you press **Register**, the CNAME resolves, **Done** passes and the
change continues on its own — the site file appears under `dev/fake-root/nginx/sites-available/`
(named without the `.conf` suffix, the Debian convention this helper follows).

To watch a *blocked* record instead, put a wrong target in `cname.json`:

    # dev only: make the record point elsewhere, then run the change
    python -c "import json,pathlib; p=pathlib.Path('dev/fake-root/cname.json'); d=json.loads(p.read_text()); d['shop.planckly.com']='wrong.auth.acme-dns.io'; p.write_text(json.dumps(d))"

The step then says `no DNS entry found`, offers the correct record with its Copy button and **Done**;
fix the entry and press Done to carry on. Delete the key to hand the check back to the registration.

That means the registration targets it prints are **synthesised**:

```
_acme-challenge.shop.planckly.com  CNAME  shop-planckly-com.auth.acme-dns.io
```

`shop-planckly-com.auth.acme-dns.io` is `name.replace(".", "-") + ".auth.acme-dns.io"` — a shape,
not an account. Pointing real DNS at it is harmless and will never validate: in this harness the
CNAME check is answered by the `dig` stub, which reads `dev/fake-root/cname.json`. That is why the
step goes green locally and would fail on a host that asks the real resolver.

Use this level for: does my change render, does the chain run, do the steps and buttons appear.

## 1.5 Two hosts in containers — `dev/hosts/`

Two Ubuntu containers, one database: the only level that exercises a second kernel, the adopt job and
the sealed registration.

```powershell
docker compose -f dev/hosts/docker-compose.yml up -d --build
.venv/Scripts/python.exe dev/hosts/twins.py
```

See [dev/hosts/README.md](dev/hosts/README.md). The browser walkthrough is E2E=1 pytest tests/e2e/test_two_hosts.py (Playwright, skipped unless E2E=1). It found four real bugs the single-host harness could
not (one of them broke the review step of every change on a real host).

## 2. A staging issuance — a real certificate, off production

Everything is real except the CA: real acme-dns, real DNS, real certbot, real nginx, and a
**Let's Encrypt staging** certificate (untrusted chain, no rate limits, throw away afterwards).

Prerequisites:

- a machine that is not a production host (a VM is fine), with `deploy/install.sh` run (it installs
  certbot's acme-dns hook too, so nothing else needs setting up) and the console configured with its
  own `host_id`;
- **a name in a domain you control** — staging still validates the challenge, so the CNAME must
  really resolve. A throwaway subdomain of a domain you own is the cheapest option;
- the real acme-dns service (the default: `NAP_ACME_REGISTER=https://auth.acme-dns.io/register`).

Then:

1. Add the site through the console as usual, and press **Register** when the DNS step asks. It
   writes a real registration locally and hands you a real `…auth.acme-dns.io` target.
2. Create the CNAME at the DNS provider. Wait for it: `dig +short CNAME _acme-challenge.<name>`
   must return that target before anything else is worth doing.
3. Press **Done**. The dry run now passes and the real run follows.
4. Point certbot at staging. The helper reads `NAP_CERTBOT_SERVER`: `staging` becomes `--staging`,
   any other value becomes `--server <url>`. On a test host where the console calls the helper
   through sudo, sudo has to keep that one variable:

   ```
   # /etc/sudoers.d/nginx-console-test  (test hosts only — never on production)
   Defaults env_keep += "NAP_CERTBOT_SERVER"
   ```

   and set it for the console's service (a drop-in is clearest):

   ```
   sudo systemctl edit nginx-console           # or: edit the unit in /etc/systemd/system
   [Service]
   Environment=NAP_CERTBOT_SERVER=staging
   sudo systemctl restart nginx-console
   ```

5. `sudo nginx-add-proxy add <name> 8080 --host 127.0.0.1 --max-body 64m` from the console (or the
   UI) and watch the run. `sudo certbot certificates` will show the lineage with `(STAGING)` next to
   it, and `openssl x509 -in /etc/letsencrypt/live/<name>/fullchain.pem -noout -issuer` names the
   staging issuer, `(STAGING) Pretend Pear` or similar.

Clean up: `sudo certbot delete --cert-name <name>`, remove the vhost the console wrote
(`/etc/nginx/sites-available/<name>.conf`), `sudo nginx -t && sudo systemctl reload nginx`.

The same seam accepts a URL, which is what the offline level uses:

```
Environment=NAP_CERTBOT_SERVER=https://localhost:14000/dir
```

**Why this cannot happen on production by accident**: sudo's `env_reset` drops `NAP_CERTBOT_SERVER`,
so the helper only ever sees it if the unit or the sudoers file deliberately keeps it — both of which
are edits to that host, not something the console can do.

## 3. Pebble — offline, deterministic, for CI

[Pebble](https://github.com/letsencrypt/pebble) is Let's Encrypt's own test ACME server. With
`pebble-challtestsrv` answering DNS, a full issuance runs with no network and no rate limits.

```yaml
# dev/pebble/docker-compose.yml — start with: docker compose -f dev/pebble/docker-compose.yml up -d
services:
  pebble:
    image: ghcr.io/letsencrypt/pebble:latest
    command: -config /test/config/pebble-config.json -dnsserver challtestsrv:8053
    environment:
      PEBBLE_VA_NOSLEEP: "1"
      PEBBLE_VA_ALWAYS_VALID: "0"
    ports: ["14000:14000", "15000:15000"]
  challtestsrv:
    image: ghcr.io/letsencrypt/pebble-challtestsrv:latest
    command: -defaultIPv4 10.30.50.2 -dns01 ":8053"
    ports: ["8055:8055", "8053:8053/udp"]
```

- certbot must trust Pebble's throwaway root:
  `REQUESTS_CA_BUNDLE=/path/to/pebble.minica.pem` (Pebble publishes one under `test/certs/`).
- the acme-dns hop can be skipped here: `NAP_ACME_REGISTER_FILE` can point at a directory of
  `<name>.json` files, and `NAP_DIG`/`NAP_ACME_HOOK` at stubs, because the thing being tested is the
  console and the helper, not acme-dns itself.
- this is the level worth wiring into CI later; today the stub harness (level 1) is what the test
  suite runs, because it needs no Docker and finishes in seconds.

## What none of these prove

The production host's own configuration: its sudoers, its systemd unit, its `/etc/nginx` includes.
`tests/deploy/` pins what can be checked from here (the thirteen sudo verbs, the unit's hardening
options, the paths), and `deploy/README-host.md` lists the rest as things to verify on the host.
