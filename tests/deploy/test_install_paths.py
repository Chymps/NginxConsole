"""The host README must describe exactly what install.sh installs — in both directions.

A README that names a path nobody writes is worse than none: it sends an operator looking for
something that moved. And a path that install.sh starts writing without being documented is
invisible to whoever lands in /root/work/nginx-console. T5.5 asks for this comparison; doing it
against install.sh's own arrays means the test cannot drift from the installer either.
"""
from __future__ import annotations

import deploypaths as dp

UNITS = ["nginx-console.service", "nginx-console-backup.service", "nginx-console-backup.timer"]


def test_install_declares_its_paths():
    written, context = dp.install_paths()
    assert written, "install.sh declares no paths"
    assert all(path.startswith("/") for path in written + context)
    assert "/opt/nginx-console" in written
    assert "/etc/sudoers.d/nginx-console" in written


def test_readme_names_every_installed_path():
    written, _ = dp.install_paths()
    text = dp.read(dp.README)
    missing = [path for path in written if path not in text]
    assert not missing, "the host README does not mention: %s" % ", ".join(missing)


def test_readme_names_no_path_that_nothing_installs():
    written, context = dp.install_paths()
    roots = written + context
    stray = [path for path in dp.absolute_paths(dp.read(dp.README)) if not dp.covered(path, roots)]
    assert not stray, "the host README names paths nothing installs: %s" % ", ".join(stray)


def test_units_only_reference_installed_paths():
    written, context = dp.install_paths()
    roots = written + context
    for unit in UNITS:
        stray = [path for path in dp.absolute_paths(dp.read(dp.DEPLOY / unit))]
        stray = [path for path in stray if not dp.covered(path, roots)]
        assert not stray, "%s references paths nothing installs: %s" % (unit, ", ".join(stray))


def test_install_paths_exist_in_the_tree_it_ships():
    """Every file install.sh copies out of the release must exist in this repo."""
    for name in ("deploy/config.example.json", "deploy/sudoers", "deploy/README-host.md",
                 "deploy/vhost-snippet.conf", "deploy/nginx-console-admin", "deploy/backup.py",
                 "script/nginx_add_proxy.py", "script/nginx_rename_site.py",
                 "script/acme_dns_hook.py"):
        assert (dp.REPO / name).is_file(), "%s is missing from the release" % name


def test_install_installs_the_acme_dns_hook_at_the_path_the_helper_uses():
    """One path, or the helper starts certbot with a hook nobody installed."""
    install = dp.read(dp.INSTALL)
    helper = dp.read(dp.REPO / "script" / "nginx_add_proxy.py")
    assert "/usr/local/bin/acme-dns-hook" in install
    assert "/usr/local/bin/acme-dns-hook" in helper
    assert "${TREE}/script/acme_dns_hook.py" in install


def test_install_never_overwrites_an_existing_registrations_file():
    """These credentials cannot be re-issued by acme-dns; the file is created only when absent."""
    text = dp.read(dp.INSTALL)
    assert "[[ ! -f /etc/letsencrypt/acme-dns/registrations.json ]]" in text
    assert "printf '{}\\n' > /etc/letsencrypt/acme-dns/registrations.json" in text


def test_install_keeps_a_replaced_hook_beside_it():
    text = dp.read(dp.INSTALL)
    assert "cmp -s" in text, "a differing hook must be detected before it is replaced"
    assert ".bak-" in text, "the replaced hook must be kept"


def test_install_replaces_the_hook_by_rename_not_by_rewriting_it():
    """certbot may be running the old hook during a deploy; rewriting it fails with ETXTBSY."""
    text = dp.read(dp.INSTALL)
    assert 'mv -f "${HOOK}.new" "${HOOK}"' in text


def test_readme_never_contains_a_database_password():
    text = dp.read(dp.README)
    assert "sslmode=require" in text, "the README should still say how the DB is secured"
    assert "postgresql://" not in text or "@" not in text.split("postgresql://", 1)[1][:80], \
        "the README looks like it embeds a database URL"
    for marker in ("password=", "PASSWORD=", "pgpass"):
        assert marker not in text, "the README mentions %r" % marker
