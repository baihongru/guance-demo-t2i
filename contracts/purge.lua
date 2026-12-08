-- KEYS: task, expiry, cleanup; ARGV: id
if redis.call('HGET', KEYS[1], 'status') ~= 'deleting' then return 0 end
local owner = redis.call('HGET', KEYS[1], 'owner')
redis.call('ZREM', 'history:' .. owner, ARGV[1])
redis.call('SREM', 'owner-active:' .. owner, ARGV[1])
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('ZREM', KEYS[3], ARGV[1])
redis.call('DEL', KEYS[1])
return 1
