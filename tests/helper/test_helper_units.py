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
