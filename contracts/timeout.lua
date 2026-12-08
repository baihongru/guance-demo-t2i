-- KEYS: task, active; ARGV: id, now_ms
local due = tonumber(redis.call('ZSCORE', KEYS[2], ARGV[1]) or '0')
if due > tonumber(ARGV[2]) then return 0 end
local state = redis.call('HGET', KEYS[1], 'status')
if state == 'queued' or state == 'running' then
  redis.call('HSET', KEYS[1], 'status', 'failed', 'stage', 'failed', 'error', 'task deadline exceeded', 'finished_ms', ARGV[2])
  redis.call('SREM', 'owner-active:' .. redis.call('HGET', KEYS[1], 'owner'), ARGV[1])
  local profile = redis.call('HGET', KEYS[1], 'profile_status')
  if profile == 'queued' or profile == 'capturing' or profile == 'exporting' then
    redis.call('HSET', KEYS[1], 'profile_status', 'failed', 'profile_error', 'execution_timeout')
    if profile == 'exporting' then redis.call('ZADD', 'profiles:cleanup', 'NX', ARGV[2], ARGV[1]) end
    redis.call('ZREM', 'profiles:exporting', ARGV[1])
  end
end
redis.call('ZREM', KEYS[2], ARGV[1])
return 1
