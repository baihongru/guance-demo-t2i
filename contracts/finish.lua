-- KEYS: task, active; ARGV: id, worker, now_ms, status, error, duration_seconds, [profile_outcome, export_timeout_ms]
if redis.call('HGET', KEYS[1], 'status') ~= 'running' or
   redis.call('HGET', KEYS[1], 'worker_id') ~= ARGV[2] then return 0 end
if tonumber(redis.call('HGET', KEYS[1], 'lease_until_ms') or '0') <= tonumber(ARGV[3]) then return 0 end
if ARGV[4] ~= 'succeeded' and ARGV[4] ~= 'failed' then return redis.error_reply('invalid terminal status') end
if ARGV[4] == 'succeeded' and redis.call('HGET', KEYS[1], 'image_ready') ~= 'true' then return redis.error_reply('image not committed') end
local outcome = ARGV[7]
local export_timeout = tonumber(ARGV[8])
redis.call('HSET', KEYS[1], 'status', ARGV[4], 'stage', ARGV[4], 'progress', '100',
  'finished_ms', ARGV[3], 'error', ARGV[5], 'duration_seconds', ARGV[6])
redis.call('ZREM', KEYS[2], ARGV[1])
redis.call('SREM', 'owner-active:' .. redis.call('HGET', KEYS[1], 'owner'), ARGV[1])
local profile = redis.call('HGET', KEYS[1], 'profile_status')
if profile == 'capturing' then
  if outcome == 'exporting' and export_timeout and export_timeout > 0 then
    redis.call('HSET', KEYS[1], 'profile_status', 'exporting')
    redis.call('ZADD', 'profiles:exporting', tonumber(ARGV[3]) + export_timeout, ARGV[1])
  else
    local reason = outcome and outcome ~= '' and outcome ~= 'exporting' and outcome or 'capture_interrupted'
    redis.call('HSET', KEYS[1], 'profile_status', 'failed', 'profile_error', reason)
  end
end
return 1
