-- KEYS: task, stream; ARGV: consumer_group, message_id
local state = redis.call('HGET', KEYS[1], 'status')
if state == 'queued' or state == 'running' then return 0 end
redis.call('XACK', KEYS[2], ARGV[1], ARGV[2])
redis.call('XDEL', KEYS[2], ARGV[2])
return 1
