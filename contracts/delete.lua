-- KEYS: task, active, cleanup, expiry; ARGV: id, owner (empty for retention), now_ms
local owner = redis.call('HGET', KEYS[1], 'owner')
if not owner then redis.call('ZREM', KEYS[4], ARGV[1]); return 404 end
if ARGV[2] ~= '' and owner ~= ARGV[2] then return 404 end
if redis.call('HGET', KEYS[1], 'status') == 'running' then
  if ARGV[2] == '' then redis.call('ZADD', KEYS[4], tonumber(ARGV[3])+30000, ARGV[1]) end
  return 409
end
redis.call('HSET', KEYS[1], 'status', 'deleting', 'stage', 'deleting')
redis.call('ZREM', 'history:' .. owner, ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('SREM', 'owner-active:' .. owner, ARGV[1])
redis.call('ZADD', KEYS[3], 'NX', ARGV[3], ARGV[1])
if redis.call('HEXISTS', KEYS[1], 'profile_status') == 1 then
  redis.call('ZADD', 'profiles:cleanup', 'NX', ARGV[3], ARGV[1])
  redis.call('ZREM', 'profiles:exporting', ARGV[1])
end
redis.call('ZREM', KEYS[4], ARGV[1])
return 202
