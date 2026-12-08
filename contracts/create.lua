-- KEYS: task, history, active, expiry, dispatch, owner-active
-- ARGV: id, owner, prompt, now_ms, queue_timeout_ms, retention_ms, active_limit, groups..., [JSON propagation carrier]
-- Optional final JSON preserves the existing group-only calling convention.
-- Redis client retries of this same invocation reuse the generated task ID.
if redis.call('EXISTS', KEYS[1]) == 1 then
  return {'created', redis.call('HGET', KEYS[1], 'group_id'), redis.call('HGET', KEYS[1], 'message_id')}
end
if redis.call('SCARD', KEYS[6]) >= tonumber(ARGV[7]) then return {'limited'} end
local count = #ARGV - 7
local carrier = nil
local profile = false
if string.sub(ARGV[#ARGV], 1, 1) == '{' then
  carrier = ARGV[#ARGV]
  count = count - 1
  if ARGV[#ARGV - 1] == 'profile=true' then
    profile = true
    count = count - 1
  end
end
local n = redis.call('INCR', KEYS[5])
local group = ARGV[8 + ((n - 1) % count)]
local fields = {'task_id', ARGV[1]}
if carrier then table.insert(fields, 'otel_context'); table.insert(fields, carrier) end
local message = redis.call('XADD', 'queue:tasks:' .. group, '*', unpack(fields))
redis.call('HSET', KEYS[1], 'task_id', ARGV[1], 'owner', ARGV[2], 'prompt', ARGV[3],
  'status', 'queued', 'stage', 'queued', 'progress', '0', 'group_id', group,
  'message_id', message, 'created_ms', ARGV[4])
if profile then redis.call('HSET', KEYS[1], 'profile_status', 'queued') end
redis.call('ZADD', KEYS[2], ARGV[4], ARGV[1])
redis.call('ZADD', KEYS[3], tonumber(ARGV[4]) + tonumber(ARGV[5]), ARGV[1])
redis.call('ZADD', KEYS[4], tonumber(ARGV[4]) + tonumber(ARGV[6]), ARGV[1])
redis.call('SADD', KEYS[6], ARGV[1])
return {'created', group, message}
