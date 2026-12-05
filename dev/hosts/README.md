# api01 + api02 in containers

Two Ubuntu 22.04 hosts, each running the real stack — nginx, the console as `nginxadmin`, the
helper as a root-owned binary reached through `deploy/sudoers` — sharing one Postgres and nothing
else. It is the closest thing to production that runs on a laptop, and it exists because the
two-host behaviours (one registration for the cluster, one chain across both hosts, one inventory
from two filesystems) cannot be proved on a single host.

```powershell
docker compose -f dev/hosts/docker-compose.yml down -v
docker compose -f dev/hosts/docker-compose.yml up -d --build
.venv/Scripts/python.exe dev/hosts/twins.py        # the walkthrough, end to end
```

`twins.py` reads the two filesystems with `docker exec`, so run it from a shell that can reach the
Docker API — a sandboxed child process cannot (the API is a named pipe).

| What | Where |
|---|---|
| api01 console | <http://127.0.0.1:9101> |
| api02 console | <http://127.0.0.1:9102> |
| login | `admin` / `dev-password-123`, TOTP `JBSWY3DPEHPK3PXP` |
| Postgres (shared) | `127.0.0.1:55433`, `postgres`/`ncdev`, database `nginx_console` |
| lookup | `docker exec nc-api01 cat /etc/nginx/sites-available/planckly` |
| reset | `docker compose -f dev/hosts/docker-compose.yml down -v` |

The site is the production `planckly` file, byte for byte — hand-written, with no
`managed-by` header, exactly as it is on the hosts. That makes it the hard case on purpose: thirteen
server blocks, a default server, certbot's own comments, and a certificate shared by three blocks.

## What is real, and what is not

Real: two separate filesystems, two nginx processes actually reloading, the helper invoked through
`sudo` with the thirteen allowed verbs and nothing else, the console running as `nginxadmin`, the
sealed `acme_registrations` row in the shared database, the chain (dry run → real run) with
`depends_on`, and the adopt job that copies a registration to the other host. The console tree is
the release tarball from `deploy/bundle.sh`, unpacked on Ubuntu 22.04 and run by Python 3.10 out of
`vendor/` — the host's runtime and wheels, not this repo's dev venv.

Stubbed, and only where a network would otherwise be needed:

| Stub | Why | What it does |
|---|---|---|
| `certbot` | no CA to talk to | writes a self-signed pair into `/etc/letsencrypt/live/<name>/`, SANs from `-d`, so `expand` sees real names |
| `dig` | no real DNS | answers from `/shared/dns.json` (the "DNS provider"), else from that host's own `registrations.json` |
| `systemctl` | no PID 1 | `reload` → `nginx -t && nginx -s reload` |
| acme-dns | no account | a container that mints a **new uuid fulldomain per call**, like the real service — which is exactly why a registration cannot be made twice |

That last row matters: a stub that derived a stable target from the name would hide the bug this rig
is here to catch. Because each call mints a new account, the second host can only work by *adopting*
the first host's registration.

## Creating a DNS record by hand

The helper's `dig` reads `/shared/dns.json` (name → target). To pretend you created a record:

```powershell
docker compose -f dev/hosts/docker-compose.yml exec -T api01 sh -c `
  'python3 -c "import json,pathlib;p=pathlib.Path(''/shared/dns.json'');d=json.loads(p.read_text()) if p.exists() else {};d[''promocue.planckly.com'']=''<target>'';p.write_text(json.dumps(d))"'
```

Or delete the file and the check falls back to each host's registration, which is what makes
`Register` → the run continue without any DNS step.

## A tour of the operations

With the two hosts up, `dev/hosts/demo_ops.py` walks the single hand-written site through every
operation and prints what the page said after each (it resets nothing itself — start from a fresh
`down -v && up -d`):

```powershell
.venv/Scripts/python.exe dev/hosts/demo_ops.py
```

It shows: the read-only hand-written page; the lift that unblocks extraction; `extract-block
--keep-cert`; a refused no-op edit and a real `edit-block`; the refusal to remove the block's
primary name; issuing the block its own certificate (through the DNS step); `add-names` and
`remove-names`; disable/enable; and restoring a previous version on both hosts.

## What `twins.py` proves
1. Both consoles answer, and both show the same two-host overview from the one database.
2. The production site page parses as hand-written: read-only cards, no add-names, and the
   file's `map`/`log_format` named as needing a lift.
3. `lift-shared` moves those directives into `conf.d` on both hosts; the blocks are untouched.
4. `extract-block` moves `chat2` into a managed file of its own. Its registration is missing, so
   the chain stops on the DNS step; **Register** on api01 gives api02 an `adopt` job, and both
   hosts then finish their dry run and real run — one registration, one CNAME target.
5. `add-names` on that new managed file expands its certificate. `docker exec cat` shows the new
   name in the file on api01 **and** api02, and the page says the block is on both hosts.
6. Extracting a shared-certificate block with *Keep the shared certificate*, then `add-names`, is
   refused with `cert_not_owned` — the page shows the reason instead of expanding somebody
   else's lineage.

## Bugs this rig found (all fixed)

- **The review page 500'd on a real host.** `vhostrender` loaded the helper with
  `spec_from_file_location`, which returns `None` for a path without a `.py` suffix — and the
  installed helper is `/usr/local/sbin/nginx-add-proxy`. The dev harness never noticed because its
  helper *is* a `.py` file. Every change's review step was broken in production.
- **A hand-written block was named after the file.** A `# site: planckly` header made the first
  block's key `planckly`, so the console offered "Add names to planckly" and refused it as an
  invalid domain.
- **A redirect block looked like a second owner of the certificate.** certbot's `listen 80` block has
  no `ssl_certificate`, so its cert name fell back to the block name and the ownership rule refused
  every `add-names` on the file.
- **A finished host still said "press Done".** The adopt job's sentence overrode the run's, so a host
  whose chain had completed asked the operator to check again.
- **The release tarball had no `migrations/`.** `install.sh` runs `migrate` from
  `/opt/nginx-console/migrations`; without it a fresh host came up with an empty schema. Found once
  the rig began booting from the real tarball.
- **A hand-written block always looked complete.** Coverage was only computed for managed files, so
  `chat2` (whose shared certificate misses it) showed a green shield. The cards now derive it from
  each host's certificates.

## Browser walkthrough (Playwright)

    docker compose -f dev/hosts/docker-compose.yml down -v --remove-orphans
    docker compose -f dev/hosts/docker-compose.yml up -d --build
    E2E=1 .venv/Scripts/python.exe -m pytest -q tests/e2e/test_two_hosts.py -s

It logs in on both consoles, lifts the file's shared directives, extracts a block through its
dialog, goes through the DNS step, checks the overview against both hosts, and expands the
certificate over a new name. The test does not reset the rig itself (this process may not talk to
the Docker API), so run the two lines above first.
