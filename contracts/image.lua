-- KEYS: task; ARGV: worker, now_ms
if redis.call('HGET', KEYS[1], 'status') ~= 'running' or redis.call('HGET', KEYS[1], 'worker_id') ~= ARGV[1] then return 0 end
if tonumber(redis.call('HGET', KEYS[1], 'lease_until_ms') or '0') <= tonumber(ARGV[2]) then return 0 end
redis.call('HSET', KEYS[1], 'image_ready', 'true')
return 1
