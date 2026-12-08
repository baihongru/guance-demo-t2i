"""Bounded verification of persisted deletion and physical artifact removal."""

import json
import time

# Only caller-supplied task/owner identifiers are inspected; no global cleanup.
REDIS_CLEANUP = """
local id, owner = ARGV[1], ARGV[2]
if redis.call('EXISTS', 'task:' .. id) ~= 0 then return 0 end
for _, key in ipairs({'tasks:active','tasks:expiry','tasks:cleanup','history:' .. owner}) do
 if redis.call('ZSCORE', key, id) then return 0 end
end
if redis.call('SISMEMBER', 'owner-active:' .. owner, id) ~= 0 then return 0 end
return 1
"""


def wait_for_cleanup(probe, timeout=90, interval=0.5):
    deadline = time.monotonic() + timeout
    state = {}
    while True:
        state = probe()
        if state.get("redis_purged") is True and state.get("directory_absent") is True:
            return state
        if time.monotonic() >= deadline:
            raise TimeoutError("Task cleanup did not complete: " + json.dumps(state))
        time.sleep(min(interval, max(0, deadline - time.monotonic())))
