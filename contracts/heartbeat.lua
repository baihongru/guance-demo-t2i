-- KEYS: task, active; ARGV: id, worker, now_ms, lease_ms, stage, progress
if redis.call('HGET', KEYS[1], 'status') ~= 'running' or
   redis.call('HGET', KEYS[1], 'worker_id') ~= ARGV[2] then return 0 end
local now = tonumber(ARGV[3])
local deadline = tonumber(redis.call('HGET', KEYS[1], 'execution_deadline_ms') or '0')
if tonumber(redis.call('HGET', KEYS[1], 'lease_until_ms') or '0') <= now or deadline <= now then return 0 end
local lease = math.min(now + tonumber(ARGV[4]), deadline)
redis.call('HSET', KEYS[1], 'lease_until_ms', lease)
if ARGV[5] ~= '' then redis.call('HSET', KEYS[1], 'stage', ARGV[5]) end
if ARGV[6] ~= '' then redis.call('HSET', KEYS[1], 'progress', ARGV[6]) end
redis.call('ZADD', KEYS[2], lease, ARGV[1])
return 1
