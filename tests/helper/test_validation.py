"""Validation vectors, shared shape with the app's own validator (tests/vectors/names.json)."""
import json
import os

import pytest

VECTORS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                       "vectors", "names.json")


def load():
    with open(VECTORS, "r", encoding="utf-8") as handle:
        return json.load(handle)


DATA = load()


@pytest.mark.parametrize("name", DATA["valid_names"])
def test_valid_name_is_accepted(env, name):
    env.register(name)
    result = env.run("add", name, "8080", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["names"]["after"] == [name]


@pytest.mark.parametrize("name", DATA["invalid_names"])
def test_invalid_name_is_refused(env, name):
    result = env.run("add", name, "8080", "--dry-run", "--json")
    assert result.rc == 2, result
    payload = result.json
    assert payload["ok"] is False
    # a value starting with "-" is caught by the option parser first, which is also a refusal
    assert payload["error"]["code"] in ("invalid_name", "usage")


@pytest.mark.parametrize("case", DATA["normalised_names"])
def test_names_are_normalised(env, case):
    env.register(case["expected"])
    result = env.run("add", case["input"], "8080", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["names"]["after"] == [case["expected"]]


@pytest.mark.parametrize("port", DATA["invalid_ports"])
def test_invalid_port_is_refused(env, port):
    result = env.run("add", "app.planckly.com", str(port), "--dry-run", "--json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] == "invalid_port"


@pytest.mark.parametrize("host", DATA["invalid_hosts"])
def test_invalid_host_is_refused(env, host):
    result = env.run("add", "app.planckly.com", "8080", "--host", host, "--dry-run", "--json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] in ("invalid_host", "usage")


@pytest.mark.parametrize("body", DATA["invalid_bodies"])
def test_invalid_max_body_is_refused(env, body):
    result = env.run("add", "app.planckly.com", "8080", "--max-body", body, "--dry-run", "--json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] in ("invalid_body", "usage")


def test_json_stdout_is_a_single_document(env):
    env.register("app.planckly.com")
    result = env.run("add", "app.planckly.com", "8080", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.out.strip().startswith("{")
    assert result.out.strip().endswith("}")
    json.loads(result.out)  # the whole stdout parses, no progress text mixed in


def test_too_many_names(env):
    names = ["n%d.planckly.com" % i for i in range(26)]
    env.register(*names)
    args = ["add", names[0], "8080", "--dry-run", "--json"]
    for name in names[1:]:
        args += ["--alias", name]
    result = env.run(*args)
    assert result.rc == 2, result
    assert result.json["error"]["code"] == "too_many_names"


def test_leading_dash_never_reaches_a_flag(env):
    result = env.run("add", "--dry-run", "8080", "--json")
    assert result.rc != 0
    assert env.calls("certbot") == []
