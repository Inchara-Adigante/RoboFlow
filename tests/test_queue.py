"""Redis queue: priority order, exclusive claims, lease expiry and rebuild from the database."""
import os
import threading
import time

import pytest

from roboflow.queue import TaskQueue

REDIS_URL = os.getenv("REDIS_URL_TEST", "redis://localhost:6379/15")


@pytest.fixture
def q():
    queue = TaskQueue.from_url(REDIS_URL)
    queue.r.flushdb()
    yield queue
    queue.r.flushdb()


def test_most_urgent_then_oldest_first(q):
    q.enqueue(1, priority=3, created_ms=1000)
    q.enqueue(2, priority=1, created_ms=3000)
    q.enqueue(3, priority=3, created_ms=500)
    assert [q.claim("R1"), q.claim("R1"), q.claim("R1"), q.claim("R1")] == [2, 3, 1, None]


def test_enqueue_twice_keeps_one_entry(q):
    q.enqueue(7, 3)
    q.enqueue(7, 3)
    assert q.depth() == {"ready": 1, "leased": 0}


def test_fifty_robots_never_claim_the_same_task(q):
    for i in range(1, 201):
        q.enqueue(i, priority=i % 5 + 1, created_ms=i)
    claimed, lock, barrier = [], threading.Lock(), threading.Barrier(50)

    def robot(n):
        client = TaskQueue.from_url(REDIS_URL)
        barrier.wait()
        while (t := client.claim(f"R{n}")) is not None:
            with lock:
                claimed.append(t)

    threads = [threading.Thread(target=robot, args=(n,)) for n in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == list(range(1, 201))          # every task exactly once
    assert q.depth() == {"ready": 0, "leased": 200}


def test_expired_lease_goes_back_to_the_front_of_its_priority(q):
    q.enqueue(10, priority=2, created_ms=1)
    q.enqueue(11, priority=2, created_ms=2)
    q.enqueue(12, priority=1, created_ms=3)
    assert q.claim("R1", lease_seconds=0.05) == 12
    assert q.claim("R2", lease_seconds=60) == 10
    time.sleep(0.1)
    assert q.requeue(q.expired()) == [12]                  # R1 went silent; R2's lease is still valid
    assert q.owner(12) is None and q.owner(10) == "R2"
    assert q.claim("R3") == 12                             # back first, still priority 1
    assert q.claim("R3") == 11


def test_ack_and_release(q):
    q.enqueue(20, priority=4)
    q.enqueue(21, priority=4)
    a = q.claim("R1")
    q.ack(a)
    b = q.claim("R1")
    q.release(b, priority=4)
    assert q.claim("R2") == b                              # released task is served again first
    assert q.depth() == {"ready": 0, "leased": 1}


def test_rebuild_after_redis_is_wiped(q):
    q.enqueue(30, 3, 1)
    q.claim("R1")                                          # 30 is leased
    rows = [(30, 3, 1), (31, 2, 2), (32, 5, 3)]            # what PostgreSQL says is still open
    q.r.delete("roboflow:ready")                           # lose the ready list
    q.rebuild(rows)
    assert q.depth() == {"ready": 2, "leased": 1}          # leased task isn't duplicated
    assert [q.claim("R2"), q.claim("R2"), q.claim("R2")] == [31, 32, None]


def test_only_the_lease_holder_can_extend_it(q):
    q.enqueue(1, 3)
    assert q.claim("R1", lease_seconds=0.05) == 1
    assert not q.extend(1, "R2", 60)                     # not R2's task
    assert q.extend(1, "R1", 60)
    time.sleep(0.1)
    assert q.expired() == []                             # extended: still R1's
    q.ack(1)
    assert not q.extend(1, "R1", 60)                     # finished tasks can't be extended


def test_requeue_moves_only_tasks_still_leased(q):
    q.enqueue(21, 2)
    q.enqueue(22, 4)
    assert q.claim("R1", lease_seconds=0.01) == 21
    assert q.claim("R2", lease_seconds=60) == 22
    time.sleep(0.05)
    assert q.expired() == [21]                           # finding them moves nothing
    assert q.depth() == {"ready": 0, "leased": 2}
    assert q.requeue([21, 99]) == [21]                   # 99 isn't leased: skipped
    assert q.owner(21) is None and q.claim("R3") == 21   # back at the front, claimable
