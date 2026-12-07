"""
Redis task queue with leases (the pattern behind SQS visibility timeouts).

    roboflow:ready       sorted set of task ids; score = priority, then age  -> most urgent, oldest first
    roboflow:leased      sorted set of task ids; score = lease deadline (unix seconds)
    roboflow:lease_owner hash task id -> robot id
    roboflow:priority    hash task id -> priority (so a requeued task returns to the front of its own priority)

claim() moves the best ready task to `leased` in one Lua script, so two robots can never claim the same task.
A working robot renews its lease with renew() (a heartbeat), so leases can be short. A robot that finishes calls
ack(); one that disappears stops renewing, its lease runs out, and requeue_expired() puts the task back at the
front of its priority. An expired lease can't be renewed: the task may already be with another robot. PostgreSQL stays the source of truth: if Redis is wiped, rebuild()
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

RENEW = """
if redis.call('HGET', KEYS[2], ARGV[1]) ~= ARGV[2] then return 0 end
local deadline = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not deadline or tonumber(deadline) < tonumber(ARGV[4]) then return 0 end
redis.call('ZADD', KEYS[1], 'XX', ARGV[3], ARGV[1])
return 1
"""

# Requeue the given ids whose lease has run out (ARGV[1] = now, ARGV[2] = priority weight, ARGV[3..] = ids).
# A lease that expired can't be renewed, so "still expired" means nobody has finished or reclaimed it since.
REQUEUE = """
local moved = {}
for i = 3, #ARGV do
    local id = ARGV[i]
    local deadline = redis.call('ZSCORE', KEYS[1], id)
    if deadline and tonumber(deadline) <= tonumber(ARGV[1]) then
        local prio = tonumber(redis.call('HGET', KEYS[4], id) or '5')
        redis.call('ZREM', KEYS[1], id)
        redis.call('HDEL', KEYS[3], id)
        redis.call('ZADD', KEYS[2], 'NX', prio * tonumber(ARGV[2]), id)
        table.insert(moved, id)
    end
end
return moved
"""


def score(priority: int, created_ms: int) -> int:
    return priority * PRIORITY_WEIGHT + created_ms


class TaskQueue:
    def __init__(self, client: redis.Redis):
        self.r = client
        self._claim = client.register_script(CLAIM)
        self._requeue = client.register_script(REQUEUE)
        self._renew = client.register_script(RENEW)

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

    def renew(self, task_id: int, robot_id: str, lease_seconds: float = 30) -> bool:
        """Heartbeat: extend the robot's lease. False if it no longer holds the task or the lease already ran out."""
        now = time.time()
        return bool(self._renew(keys=[LEASED, OWNER], args=[str(task_id), robot_id, now + lease_seconds, now]))

    def owner(self, task_id: int) -> str | None:
        return self.r.hget(OWNER, str(task_id))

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

    def expired(self, now: float | None = None) -> list[int]:
        """Leased tasks whose robot went silent past the deadline (read only)."""
        return [int(i) for i in self.r.zrangebyscore(LEASED, "-inf", now or time.time())]

    def requeue(self, task_ids: list[int], now: float | None = None) -> list[int]:
        """Put these expired tasks back at the front of their priority (ids no longer leased or expired are skipped)."""
        if not task_ids:
            return []
        ids = self._requeue(keys=[LEASED, READY, OWNER, PRIO],
                            args=[now or time.time(), PRIORITY_WEIGHT, *map(str, task_ids)])
        return [int(i) for i in ids]

    def requeue_expired(self, now: float | None = None) -> list[int]:
        """Tasks whose robot went silent past the lease go back to the front of the queue."""
        now = now or time.time()
        return self.requeue(self.expired(now), now)

    def rebuild(self, waiting: list[tuple[int, int, int]]) -> int:
        """Re-queue (task_id, priority, created_ms) rows from the database; already-queued ids are left alone."""
        for task_id, priority, created_ms in waiting:
            if self.r.zscore(LEASED, str(task_id)) is None:
                self.enqueue(task_id, priority, created_ms)
        return len(waiting)

    def depth(self) -> dict[str, int]:
        return {"ready": self.r.zcard(READY), "leased": self.r.zcard(LEASED)}

    def snapshot(self, now: float | None = None) -> dict:
        """Queue state for monitoring: depths, leases past their deadline not yet swept, and who holds what."""
        now = now or time.time()
        with self.r.pipeline() as p:
            p.zcard(READY).zcard(LEASED).zcount(LEASED, "-inf", now).hgetall(OWNER)
            ready, leased, expired, owners = p.execute()
        return {"ready": ready, "leased": leased, "expired_not_swept": expired,
                "holders": {int(t): r for t, r in owners.items()}}
