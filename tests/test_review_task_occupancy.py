"""Review tasks share a node; normal tasks still occupy it exclusively.

``TaskNodeBinding`` has ``unique(node_id)`` — our own lock that pins one node to
one task. A review must not take that lock: it already holds a
``ReviewNodeLease`` slot, and the exclusive binding would cap a node at one
review no matter how much capacity it advertises. These tests lock in that split
and the session-id bookkeeping that makes review sessions stoppable.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from tortoise import Tortoise

from monkeycode_compat import task_service as module
from monkeycode_compat.models_review import ReviewNodeLease
from monkeycode_compat.models_task import TaskNodeBinding

_MODULES = [
    "monkeycode_compat.models_task",
    "monkeycode_compat.models_review",
]


@pytest_asyncio.fixture
async def db():
    await Tortoise.init(
        db_url="sqlite://:memory:", modules={"monkeycode_compat": _MODULES}
    )
    await Tortoise.generate_schemas()
    try:
        yield
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_exclusive_binding_rejects_a_second_task_on_one_node(db):
    """The normal-task lock is unchanged: one node, one task."""
    common = {"group_id": uuid.uuid4(), "user_id": uuid.uuid4()}
    await TaskNodeBinding.create(id=uuid.uuid4(), task_id=uuid.uuid4(), node_id="n1", **common)
    from tortoise.exceptions import IntegrityError

    with pytest.raises(IntegrityError):
        await TaskNodeBinding.create(id=uuid.uuid4(), task_id=uuid.uuid4(), node_id="n1", **common)


@pytest.mark.asyncio
async def test_review_leases_let_two_reviews_share_a_node(db):
    """Two reviews coexist on one node because they use slots, not the lock."""
    project_id = uuid.uuid4()
    for slot in (1, 2):
        await ReviewNodeLease.create(
            id=uuid.uuid4(), node_id="n1", project_id=project_id,
            event_id=uuid.uuid4(), slot=slot, status="active",
        )
    assert await ReviewNodeLease.filter(node_id="n1", status="active").count() == 2
    # No exclusive binding was taken, so a normal task could still claim the node.
    assert await TaskNodeBinding.filter(node_id="n1").exists() is False


@pytest.mark.asyncio
async def test_record_session_id_writes_to_the_lease_for_reviews(db):
    """A review's session id lands on its lease, not on a TaskNodeBinding."""
    lease = await ReviewNodeLease.create(
        id=uuid.uuid4(), node_id="n1", event_id=uuid.uuid4(), slot=1, status="active",
    )
    await module.task_service._record_session_id(None, str(lease.id), "sess-1")
    refreshed = await ReviewNodeLease.get(id=lease.id)
    assert refreshed.session_id == "sess-1"


@pytest.mark.asyncio
async def test_record_session_id_prefers_the_exclusive_binding(db):
    """Normal tasks keep storing the session id on their binding row."""
    binding = await TaskNodeBinding.create(
        id=uuid.uuid4(), task_id=uuid.uuid4(), node_id="n1",
        group_id=uuid.uuid4(), user_id=uuid.uuid4(),
    )
    await module.task_service._record_session_id(binding, "", "sess-2")
    refreshed = await TaskNodeBinding.get(id=binding.id)
    assert refreshed.session_id == "sess-2"


@pytest.mark.asyncio
async def test_release_node_tears_down_a_review_session_and_frees_the_slot(db, monkeypatch):
    """_release_node must handle the lease kind, not just the binding kind."""
    task_id = uuid.uuid4()
    lease = await ReviewNodeLease.create(
        id=uuid.uuid4(), node_id="n1", event_id=uuid.uuid4(), task_id=task_id,
        slot=1, status="active", session_id="sess-3",
    )
    deleted: list[str] = []

    class FakeClient:
        enabled = True

        async def delete_node_session(self, session_id):
            deleted.append(session_id)

    monkeypatch.setattr(module, "get_local_node_client", lambda: FakeClient())
    await module.task_service._release_node(task_id)
    assert deleted == ["sess-3"]
    assert await ReviewNodeLease.filter(id=lease.id).exists() is False


@pytest.mark.asyncio
async def test_release_node_is_a_noop_without_any_occupancy(db, monkeypatch):
    monkeypatch.setattr(module, "get_local_node_client", lambda: SimpleNamespace(enabled=False))
    await module.task_service._release_node(uuid.uuid4())  # must not raise
