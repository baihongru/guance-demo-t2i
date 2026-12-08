-- Explicit maintenance operation: all API and worker writers must be stopped.
-- ARGV: configured groups. Validate every rename before changing any key.
local reserved = {active=true, expiry=true, cleanup=true, dead=true}
for _, group in ipairs(ARGV) do
  if group == 'dead' and redis.call('TYPE', 'tasks:dead').ok == 'stream' then
    for _, info in ipairs(redis.call('XINFO','GROUPS','tasks:dead')) do
      for i = 1, #info, 2 do
        if info[i] == 'name' and info[i+1] == 'workers' then
          return redis.error_reply('legacy execution queue conflicts with dead letters; manual recovery required')
        end
      end
    end
  end
  local old = 'tasks:' .. group
  if redis.call('TYPE', old).ok == 'stream' and not reserved[group] then
    if redis.call('EXISTS', 'queue:tasks:' .. group) == 1 then
      return redis.error_reply('both legacy and new queue exist; reconcile before migration')
    end
  elseif reserved[group] and group ~= 'dead' and redis.call('TYPE', old).ok == 'stream' then
    return redis.error_reply('legacy queue conflicts with a state index; manual recovery required')
  end
end
local migrated = 0
for _, group in ipairs(ARGV) do
  if not reserved[group] and redis.call('TYPE', 'tasks:' .. group).ok == 'stream' then
    redis.call('RENAME', 'tasks:' .. group, 'queue:tasks:' .. group)
    migrated = migrated + 1
  end
end
return migrated
