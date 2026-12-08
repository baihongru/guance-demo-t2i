-- KEYS: task, exporting; ARGV: id, worker, group, operation, now_ms, data, digest
local task, exporting = KEYS[1], KEYS[2]
local id, worker, group, operation, now = ARGV[1], ARGV[2], ARGV[3], ARGV[4], tonumber(ARGV[5])
local state = redis.call('HGET', task, 'status')
local profile = redis.call('HGET', task, 'profile_status')
if operation == 'expire' then
  local due = tonumber(redis.call('ZSCORE', exporting, id) or '0')
  if due > now then return 409 end
  if profile == 'exporting' and state and state ~= 'deleting' then
    redis.call('HSET', task, 'profile_status', 'failed', 'profile_error', 'export_interrupted')
    redis.call('ZADD', 'profiles:cleanup', 'NX', now, id)
  end
  redis.call('ZREM', exporting, id)
  return 204
end
if not state or state == 'deleting' or not profile then return 404 end
if worker ~= redis.call('HGET', task, 'worker_id') or group ~= redis.call('HGET', task, 'group_id') then return 403 end
if operation == 'fail' and (profile == 'capturing' or profile == 'exporting') then
  redis.call('HSET', task, 'profile_status', 'failed', 'profile_error', ARGV[6])
  if profile == 'exporting' then redis.call('ZADD', 'profiles:cleanup', 'NX', now, id) end
  redis.call('ZREM', exporting, id)
  return 204
end
if operation == 'check' or operation == 'commit' then
  if profile == 'ready' then
    if ARGV[7] == redis.call('HGET', task, 'profile_digest') then return 208 end
    return 409
  end
  if profile ~= 'exporting' or tonumber(redis.call('ZSCORE', exporting, id) or '0') <= now then return 409 end
  if state == 'running' and tonumber(redis.call('HGET', task, 'lease_until_ms') or '0') <= now then return 409 end
  if operation == 'commit' then
    redis.call('HSET', task, 'profile_status', 'ready', 'profile_metadata', ARGV[6], 'profile_digest', ARGV[7])
    redis.call('ZREM', exporting, id)
  end
  return 204
end
return 409
