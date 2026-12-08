-- KEYS: task, active; ARGV: id, worker, now_ms, lease_ms, execution_timeout_ms
if redis.call('HGET', KEYS[1], 'status') ~= 'queued' then return 0 end
local due = tonumber(redis.call('ZSCORE', KEYS[2], ARGV[1]) or '0')
if due <= tonumber(ARGV[3]) then return 0 end
local deadline = tonumber(ARGV[3]) + tonumber(ARGV[5])
local lease = math.min(tonumber(ARGV[3]) + tonumber(ARGV[4]), deadline)
redis.call('HSET', KEYS[1], 'status', 'running', 'worker_id', ARGV[2],
  'started_ms', ARGV[3], 'lease_until_ms', lease, 'execution_deadline_ms', deadline, 'stage', 'starting')
redis.call('ZADD', KEYS[2], lease, ARGV[1])
if redis.call('HGET', KEYS[1], 'profile_status') == 'queued' then
  redis.call('HSET', KEYS[1], 'profile_status', 'capturing')
end
return 1
