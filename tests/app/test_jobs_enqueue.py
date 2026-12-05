"""The job chain is inserted atomically: a job never exists without its dependency (REVIEW 1.7)."""
import uuid

from httpkit import FakePool

from nginx_console import jobs
from nginx_console.validate import ChangeRequest


def request_() -> ChangeRequest:
    return ChangeRequest(action="add-names", names=["api.app.planckly.com"],
                         site="app.planckly.com", block="app.planckly.com")


async def test_the_whole_chain_is_one_insert_with_dependencies_and_one_commit():
    pool = FakePool()
    pool.next_row = (uuid.uuid4(),)
    applies = await jobs.enqueue_run(pool, group_id=uuid.uuid4(), hosts=["api01", "api02"],
                                     user_id=str(uuid.uuid4()), request=request_())
    inserts = [(sql, params) for sql, params in pool.executed if sql.startswith("INSERT INTO jobs")]
    assert len(inserts) == 4, "a dry run and a real run per host"
    assert all("depends_on" in sql for sql, _ in inserts)
    assert pool.commits == 1, "one transaction, so no window where a job has no dependency"
    assert len(applies) == 2
    # each dry run depends on the previous host's real run; each real run on its own dry run
    depends = [params[7] for _sql, params in inserts]
    assert depends[0] is None
    assert depends[2] == depends[1]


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
