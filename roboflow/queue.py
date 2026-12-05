"""
Redis task queue with leases (the pattern behind SQS visibility timeouts).

    roboflow:ready       sorted set of task ids; score = priority, then age  -> most urgent, oldest first
    roboflow:leased      sorted set of task ids; score = lease deadline (unix seconds)
    roboflow:lease_owner hash task id -> robot id
    roboflow:priority    hash task id -> priority (so a requeued task returns to the front of its own priority)

claim() moves the best ready task to `leased` in one Lua script, so two robots can never claim the same task.
A robot that finishes calls ack(); a robot on a long trip extends its leases with heartbeats (extend()); one that
disappears simply lets its lease run out, and requeue_expired() puts
the task back at the front of its priority. PostgreSQL stays the source of truth: if Redis is wiped, rebuild()
re-queues every task the database says is still waiting.
"""
import time

import redis

READY, LEASED, OWNER, PRIO = "roboflow:ready", "roboflow:leased", "roboflow:lease_owner", "roboflow:priority"
PRIORITY_WEIGHT = 10**13          # priority dominates; milliseconds since epoch (~1.8e12) break ties by age

CLAIM = """
local ids = redis.call('ZRANGE', KEYS[1], 0, 0)
if #ids == 0 then return false end
redis.call('ZREM', KEYS[1], ids[1])
redis.call('ZADD', KEYS[2], ARGV[1], ids[1])
redis.call('HSET', KEYS[3], ids[1], ARGV[2])
return ids[1]
"""

REQUEUE_EXPIRED = """
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
for _, id in ipairs(ids) do
    local prio = tonumber(redis.call('HGET', KEYS[4], id) or '5')
    redis.call('ZREM', KEYS[1], id)
    redis.call('HDEL', KEYS[3], id)
    redis.call('ZADD', KEYS[2], 'NX', prio * tonumber(ARGV[2]), id)
end
return ids
"""

EXTEND = """
if redis.call('HGET', KEYS[2], ARGV[1]) ~= ARGV[2] then return 0 end
return redis.call('ZADD', KEYS[1], 'XX', 'CH', ARGV[3], ARGV[1]) + 1
"""


def score(priority: int, created_ms: int) -> int:
    return priority * PRIORITY_WEIGHT + created_ms


class TaskQueue:
    def __init__(self, client: redis.Redis):
        self.r = client
        self._claim = client.register_script(CLAIM)
        self._requeue = client.register_script(REQUEUE_EXPIRED)
        self._extend = client.register_script(EXTEND)

    @classmethod
    def from_url(cls, url: str) -> "TaskQueue":
        return cls(redis.Redis.from_url(url, decode_responses=True))

    def enqueue(self, task_id: int, priority: int, created_ms: int | None = None) -> None:
        with self.r.pipeline() as p:
            p.hset(PRIO, str(task_id), priority)
            p.zadd(READY, {str(task_id): score(priority, created_ms or int(time.time() * 1000))}, nx=True)
            p.execute()

    def claim(self, robot_id: str, lease_seconds: float = 30) -> int | None:
        task_id = self._claim(keys=[READY, LEASED, OWNER], args=[time.time() + lease_seconds, robot_id])
        return int(task_id) if task_id else None

    def owner(self, task_id: int) -> str | None:
        return self.r.hget(OWNER, str(task_id))

    def extend(self, task_id: int, robot_id: str, lease_seconds: float) -> bool:
        """Push the lease deadline out, only if this robot still holds the task (it may already have expired)."""
        return bool(self._extend(keys=[LEASED, OWNER], args=[str(task_id), robot_id, time.time() + lease_seconds]))

    def ack(self, task_id: int) -> None:
        """The task is finished (or abandoned for good): forget it."""
        with self.r.pipeline() as p:
            p.zrem(LEASED, str(task_id)).hdel(OWNER, str(task_id)).zrem(READY, str(task_id)).hdel(PRIO, str(task_id))
            p.execute()

    def release(self, task_id: int, priority: int) -> None:
        """Give a leased task back right away (e.g. the robot reported a failure and will retry later)."""
        with self.r.pipeline() as p:
            p.zrem(LEASED, str(task_id)).hdel(OWNER, str(task_id))
            p.zadd(READY, {str(task_id): score(priority, 0)}, nx=True)       # 0 = front of its priority
            p.execute()

    def requeue_expired(self, now: float | None = None) -> list[int]:
        """Tasks whose robot went silent past the lease go back to the front of the queue."""
        ids = self._requeue(keys=[LEASED, READY, OWNER, PRIO], args=[now or time.time(), PRIORITY_WEIGHT])
        return [int(i) for i in ids]

    def rebuild(self, waiting: list[tuple[int, int, int]]) -> int:
        """Re-queue (task_id, priority, created_ms) rows from the database; already-queued ids are left alone."""
        for task_id, priority, created_ms in waiting:
            if self.r.zscore(LEASED, str(task_id)) is None:
                self.enqueue(task_id, priority, created_ms)
        return len(waiting)

    def depth(self) -> dict[str, int]:
        return {"ready": self.r.zcard(READY), "leased": self.r.zcard(LEASED)}
