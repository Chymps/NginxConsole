"""The job chain is inserted atomically: a job never exists without its dependency (REVIEW 1.7)."""
import json
import uuid

from httpkit import FakePool

from nginx_console import jobs
from nginx_console.validate import ChangeRequest


def request_() -> ChangeRequest:
    return ChangeRequest(action="add-names", names=["api.app.planckly.com"],
                         site="app.planckly.com", block="app.planckly.com")


async def test_every_host_is_checked_before_any_host_is_changed():
    """The run cannot leave api01 applied while api02 is still waiting for its CNAME."""
    pool = FakePool()
    ids = [str(uuid.uuid4()) for _ in range(4)]
    pool.next_rows = [(item,) for item in ids]
    applies = await jobs.enqueue_run(pool, group_id=uuid.uuid4(), hosts=["api01", "api02"],
                                     user_id=str(uuid.uuid4()), request=request_())
    inserts = [(sql, params) for sql, params in pool.executed if sql.startswith("INSERT INTO jobs")]
    assert len(inserts) == 4, "a dry run and a real run per host"
    assert all("depends_on" in sql for sql, _ in inserts)
    assert pool.commits == 1, "one transaction, so no window where a job has no dependency"
    assert len(applies) == 2
    assert [(params[2], params[4]) for _sql, params in inserts] == [
        ("api01", "preview"), ("api02", "preview"), ("api01", "apply"), ("api02", "apply")]
    depends = [params[7] for _sql, params in inserts]
    assert depends == [None, ids[0], ids[1], ids[2]], \
        "preview 2 follows preview 1; apply 1 waits for BOTH previews; apply 2 follows apply 1"
    assert [params[1] for _sql, params in inserts[2:]] == ids[:2], \
        "each real run still names the preview it belongs to"
    payloads = [json.loads(params[5]) for _sql, params in inserts]
    assert "dns_checked" not in payloads[0], "the first host performs the shared CNAME check"
    assert payloads[1].get("dns_checked") is True, "the second host reuses its result"
    assert "dns_checked" not in payloads[2], "the first host's real run still checks"
    assert payloads[3].get("dns_checked") is True


async def test_the_first_host_always_performs_the_shared_check():
    """A stale flag on the base request must never let every host skip the one real DNS check."""
    from dataclasses import replace

    pool = FakePool()
    ids = [str(uuid.uuid4()) for _ in range(4)]
    pool.next_rows = [(item,) for item in ids]
    await jobs.enqueue_run(pool, group_id=uuid.uuid4(), hosts=["api01", "api02"],
                           user_id=str(uuid.uuid4()),
                           request=replace(request_(), dns_checked=True))
    payloads = [json.loads(params[5]) for sql, params in pool.executed
                if sql.startswith("INSERT INTO jobs")]
    assert "dns_checked" not in payloads[0]
    assert payloads[1].get("dns_checked") is True


async def test_an_adopt_job_can_carry_its_dependency_in_the_insert():
    pool = FakePool()
    pool.next_row = (uuid.uuid4(),)
    parent = str(uuid.uuid4())
    await jobs.enqueue(pool, group_id=uuid.uuid4(), source_group=None, host="api02",
                       user_id=str(uuid.uuid4()), kind="adopt",
                       request=ChangeRequest(action="register-adopt", names=["a.planckly.com"]),
                       depends_on=parent)
    sql, params = [row for row in pool.executed if row[0].startswith("INSERT INTO jobs")][0]
    assert "depends_on" in sql and params[7] == parent
