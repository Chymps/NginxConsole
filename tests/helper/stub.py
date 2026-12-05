"""Stub external programs for the helper tests.

Invoked as: python stub.py <tool> <args...>
Every call is appended to $NAP_STUB_LOG as one JSON line, so a test can assert the
exact argv the helper would have passed to certbot, nginx, curl, dig, systemctl, or
the legacy script. Nothing here touches a real binary, a real nginx, or the network.
"""
import json
import os
import sys


def log_call(tool, argv):
    path = os.environ.get("NAP_STUB_LOG")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"tool": tool, "argv": argv}) + "\n")


def sidecar(path):
    return path + ".json"


def main():
    tool, argv = sys.argv[1], sys.argv[2:]
    log_call(tool, argv)

    if tool == "certbot":
        return certbot(argv)
    if tool == "nginx":
        return nginx(argv)
    if tool == "systemctl":
        return systemctl(argv)
    if tool == "openssl":
        return openssl(argv)
    if tool == "curl":
        return curl(argv)
    if tool == "dig":
        return dig(argv)
    if tool == "legacy":
        print(json.dumps({"tool": "legacy", "argv": argv}))
        return 0
    print("unknown stub tool: %s" % tool, file=sys.stderr)
    return 90


def flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else ""


def certbot(argv):
    os.environ.get("NAP_STUB_CERTBOT_FAIL") and sys.exit(1)
    cert_name = flag(argv, "--cert-name") or flag(argv, "-d")
    names = [argv[i + 1] for i, item in enumerate(argv) if item == "-d"]
    live = os.path.join(os.environ["NAP_LE_DIR"], "live", cert_name)
    os.makedirs(live, exist_ok=True)
    for item in ("fullchain.pem", "privkey.pem", "chain.pem"):
        with open(os.path.join(live, item), "w", encoding="utf-8") as handle:
            handle.write("stub\n")
    previous = sidecar(os.path.join(live, "fullchain.pem"))
    existing = []
    if os.path.isfile(previous):
        with open(previous, "r", encoding="utf-8") as handle:
            existing = json.load(handle).get("sans", [])
    merged = existing + [name for name in names if name not in existing]
    with open(previous, "w", encoding="utf-8") as handle:
        json.dump({"sans": merged, "cn": cert_name,
                   "not_after": os.environ.get("NAP_STUB_NOT_AFTER", "Mar  2 12:00:00 2027 GMT")},
                  handle)
    print("stub certbot: issued %s for %s" % (cert_name, ",".join(merged)))
    return 0


def nginx(argv):
    if "-v" in argv:
        print("nginx version: nginx/1.18.0 (Ubuntu)", file=sys.stderr)
        return 0
    if "-t" in argv:
        marker = os.environ.get("NAP_STUB_NGINX_T_FAIL")
        if marker and os.path.exists(marker):
            print("nginx: [emerg] unknown directive in /etc/nginx/sites-enabled/x.conf", file=sys.stderr)
            return 1
        print("nginx: the configuration file /etc/nginx/nginx.conf syntax is ok", file=sys.stderr)
        print("nginx: configuration file /etc/nginx/nginx.conf test is successful", file=sys.stderr)
        return 0
    return 0


def systemctl(argv):
    if argv[:2] == ["is-active", "nginx"]:
        print("active")
        return 0
    if argv[:2] == ["is-active", "certbot.timer"]:
        if os.environ.get("NAP_STUB_TIMER_INACTIVE"):
            print("inactive")
            return 3
        print("active")
        return 0
    if argv[:1] == ["list-timers"] and "certbot.timer" in argv:
        if os.environ.get("NAP_STUB_TIMER_INACTIVE"):
            print("0 timers listed.")
            return 0
        print("NEXT                         LEFT      LAST                         "
              "PASSED  UNIT           ACTIVATES")
        print("Sun 2026-12-06 03:10:00 UTC  7h left   Sat 2026-12-05 03:10:00 UTC  "
              "17h ago certbot.timer  certbot.service")
        return 0
    if argv[:1] == ["show"] and "certbot.timer" in argv:
        # A timer that is not scheduled reports zero, which the helper reads as "unknown".
        print("NextElapseUSecMonotonic=0" if os.environ.get("NAP_STUB_TIMER_INACTIVE")
              else "NextElapseUSecMonotonic=86400000000")
        return 0
    if argv[:2] == ["reload", "nginx"]:
        marker = os.environ.get("NAP_STUB_RELOAD_FAIL")
        if marker and os.path.exists(marker):
            print("Job for nginx.service failed", file=sys.stderr)
            return 1
        return 0
    return 0


def openssl(argv):
    path = flag(argv, "-in")
    data = {}
    if path and os.path.isfile(sidecar(path)):
        with open(sidecar(path), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    sans = data.get("sans", [])
    subject = "subject=CN = %s" % (data.get("cn") or (sans[0] if sans else "unknown"))
    if "-subject" in argv or "-ext" in argv:
        print(subject)
        print("issuer=O = Let's Encrypt, CN = R3")
        print("serial=0A1B2C3D")
        print("notBefore=%s" % data.get("not_before", "Dec  3 00:00:00 2026 GMT"))
        print("notAfter=%s" % data.get("not_after", "Mar  2 12:00:00 2027 GMT"))
        print("X509v3 Subject Alternative Name: ")
        print("    " + ", ".join("DNS:" + name for name in sans))
    return 0


def curl(argv):
    code = os.environ.get("NAP_STUB_PROBE", "200")
    sys.stdout.write(code)
    return 0


def dig(argv):
    # The helper may put a resolver (`@1.1.1.1`) after the name, so find the query, not argv[-1].
    name = next((arg for arg in argv if arg.startswith("_acme-challenge.")), "")
    if name.startswith("_acme-challenge."):
        name = name[len("_acme-challenge."):]
    mapping = {}
    path = os.environ.get("NAP_STUB_CNAME")
    if "@1.1.1.1" in argv:
        # A test can answer the public-resolver retry differently from the local one.
        path = os.environ.get("NAP_STUB_CNAME_FALLBACK") or path
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as handle:
            mapping = json.load(handle)
    target = mapping.get(name)
    if target:
        print(target)
        return 0
    # No explicit record for this name: the dev harness answers from the registrations the helper
    # has actually written, so clicking Register makes the record resolve and the change can carry
    # on. An explicit entry above always wins, which is how a mismatch stays testable.
    registrations = os.environ.get("NAP_STUB_REGISTRATIONS")
    if registrations and os.path.isfile(registrations):
        with open(registrations, "r", encoding="utf-8") as handle:
            try:
                registered = json.load(handle)
            except ValueError:
                registered = {}
        entry = registered.get(name) or {}
        if entry.get("fulldomain"):
            print(entry["fulldomain"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
