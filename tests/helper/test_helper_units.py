"""Helper functions with no filesystem dependency, imported in-process.

`covers()` decides both certificate reuse and the console's "not covered" flags, so a wrong
answer here silently mislabels a site. It is a pure function; importing the helper does not run
`main()`.
"""
import importlib.util
import os

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = os.path.join(os.path.dirname(os.path.dirname(HERE)), "script", "nginx_add_proxy.py")


def load():
    spec = importlib.util.spec_from_file_location("nginx_add_proxy_under_test", HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_wildcard_covers_exactly_one_label():
    covers = load().covers
    assert covers(["*.a.com"], "x.a.com") is True
    assert covers(["*.a.com"], "x.y.a.com") is False, "a wildcard is one label, not any depth"
    assert covers(["*.a.com"], "a.com") is False, "the bare domain is not covered"
    assert covers(["*.a.com"], "x-b.a.com") is True


def test_an_exact_name_is_not_extended_by_a_wildcard_entry():
    covers = load().covers
    assert covers(["a.com"], "x.a.com") is False
    assert covers(["a.com"], "a.com") is True


def test_one_covering_san_is_enough():
    covers = load().covers
    assert covers(["other.com", "*.a.com"], "x.a.com") is True
    assert covers([], "x.a.com") is False


def test_a_write_is_restored_on_rollback(tmp_path):
    """SIGTERM mid-change must not leave a half-written vhost (DESIGN §5.9)."""
    helper = load()
    path = tmp_path / "vhost"
    path.write_text("old\n", encoding="utf-8")
    helper.write_atomic(str(path), "new\n")
    assert path.read_text(encoding="utf-8") == "new\n"
    assert helper.rollback_writes() == [str(path)]
    assert path.read_text(encoding="utf-8") == "old\n"


def test_rollback_removes_a_file_it_created(tmp_path):
    helper = load()
    path = tmp_path / "brand-new"
    helper.write_atomic(str(path), "content\n")
    helper.rollback_writes()
    assert not path.exists()


def test_a_committed_write_is_not_rolled_back(tmp_path):
    helper = load()
    path = tmp_path / "vhost"
    path.write_text("old\n", encoding="utf-8")
    helper.write_atomic(str(path), "new\n")
    helper.commit_writes()
    helper.rollback_writes()
    assert path.read_text(encoding="utf-8") == "new\n"


def test_managed_means_the_header_says_so_and_only_then(tmp_path):
    """`managed` decides whether the helper may edit a file: the words in a comment are not it."""
    helper = load()
    path = tmp_path / "vhost"

    def site(text):
        path.write_text(text, encoding="utf-8")
        return helper.Site(str(path), enabled=True)

    assert site(helper.render_file(site="a.com", blocks=[dict(
        names=["a.com"], upstream_host="127.0.0.1", upstream_port=8080, max_body="1m",
        cert="/c", key="/k", cert_name="a.com")])).managed is True
    assert site("# managed-by: nginx-add-proxy\nserver { listen 443 ssl; }\n").managed is True
    assert site("server {\n    listen 443 ssl;\n}\n"
                "# managed-by: nginx-add-proxy in a body comment\n").managed is False
    assert site("server {\n    # managed-by: nginx-add-proxy\n}\n").managed is False


def test_a_dns_timeout_keeps_the_cname_target_to_create(monkeypatch):
    """The timeout that hid haymo.planckly.com's CNAME: a slow resolver must not abort the check."""
    import subprocess

    helper = load()

    def hung(argv, timeout=None, stdin=None):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(helper, "run", hung)
    rows = helper.check_prereqs(
        helper.Context({}), ["slow.planckly.com"],
        {"slow.planckly.com": {"fulldomain": "slow.auth.acme-dns.io"}})
    row = rows[0]
    assert row["registered"] is True, "the registration is known before DNS is asked"
    assert row["cname_target"] == "slow.auth.acme-dns.io", "the record to create must survive"
    assert row["cname_check"] == "unavailable"
    assert row["cname_ok"] is False
    assert "still the one to create" in row["detail"]
    assert "did not answer" in row["detail"]


def test_a_timeout_from_the_local_resolver_can_fall_back_to_the_public_one(monkeypatch):
    import subprocess

    helper = load()

    def answer_or_hang(argv, timeout=None, stdin=None):
        if "@1.1.1.1" in argv:
            return subprocess.CompletedProcess(argv, 0, "fast.auth.acme-dns.io\n", "")
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(helper, "run", answer_or_hang)
    and_then = helper.check_prereqs(
        helper.Context({}), ["fast.planckly.com"],
        {"fast.planckly.com": {"fulldomain": "fast.auth.acme-dns.io"}})[0]
    assert and_then["cname_ok"] is True
    assert and_then["cname_check"] == "ok"
    assert "resolved by 1.1.1.1" in and_then["detail"]
    assert "did not answer" in and_then["detail"], "the local resolver's failure stays visible"


def test_a_host_trusting_the_shared_cname_check_does_not_dig(monkeypatch):
    """Later hosts still check their own credentials and hook, but must not repeat DNS."""
    helper = load()
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise AssertionError("a shared CNAME check must not run dig again on this host")

    monkeypatch.setattr(helper, "run", fail)
    ctx = helper.Context({})
    ctx.dns_checked = True
    rows = helper.check_prereqs(
        ctx, ["shared.planckly.com"], {"shared.planckly.com": {"fulldomain": "shared.auth.acme-dns.io"}})
    assert calls == []
    assert rows[0]["cname_ok"] is True
    assert rows[0]["cname_check"] == "shared"
    assert "already checked once" in rows[0]["detail"]
    missing = helper.check_prereqs(ctx, ["missing.planckly.com"], {})[0]
    assert missing["registered"] is False and missing["cname_ok"] is False, \
        "a missing local registration is still a failure on this host"


def test_an_unexpected_exception_rolls_back_the_write(tmp_path, monkeypatch):
    """VERIFY A8: the catch-all must not leave a written, untested vhost behind."""
    helper = load()
    nginx = tmp_path / "nginx"
    (nginx / "sites-available").mkdir(parents=True)
    vhost = nginx / "sites-available" / "app.planckly.com"
    vhost.write_text("old\n", encoding="utf-8")
    monkeypatch.setenv("NAP_NGINX_DIR", str(nginx))
    monkeypatch.setenv("NAP_LE_DIR", str(tmp_path / "le"))
    monkeypatch.setenv("NAP_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("NAP_LOCK_FILE", str(tmp_path / "run" / "lock"))
    (tmp_path / "le").mkdir()
    (tmp_path / "archive").mkdir()
    (tmp_path / "run").mkdir()

    def boom(ctx, args, log):
        helper.write_atomic(str(vhost), "new\n")
        raise RuntimeError("nginx -t hung")

    monkeypatch.setattr(helper, "action_add", boom)
    rc = helper.main(["add", "app.planckly.com", "8080", "--json"])
    assert rc == helper.EXIT_UNEXPECTED
    assert vhost.read_text(encoding="utf-8") == "old\n", "the half-applied file must be restored"
