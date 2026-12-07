-- Atomic idempotent publish for the Redis Streams backend (shared by Rust and Python).
-- KEYS[1] stream key for the subject
-- KEYS[2] dedup key for (logical stream, idempotency key)
-- KEYS[3] subject registry (SET of subjects ever published to the logical stream)
-- ARGV[1] dedup window in ms ("0" disables dedup)
-- ARGV[2] trim rule: "0" (none), "MINID:~:<ms>" (age) or "MAXLEN:=:<n>" (count)
-- ARGV[3] subject
-- ARGV[4..] field/value pairs of the entry
-- Returns {entry_id, duplicate(0|1)}.
local dedup_ms = tonumber(ARGV[1])
if dedup_ms > 0 then
  local existing = redis.call('GET', KEYS[2])
  if existing then
    return {existing, 1}
  end
end
local id
if ARGV[2] == '0' then
  id = redis.call('XADD', KEYS[1], '*', unpack(ARGV, 4))
else
  local kind, op, val = string.match(ARGV[2], '^(%u+):([~=]):(%d+)$')
  if not kind or (kind ~= 'MINID' and kind ~= 'MAXLEN') then
    return redis.error_reply('invalid trim rule ' .. ARGV[2])
  end
  id = redis.call('XADD', KEYS[1], kind, op, val, '*', unpack(ARGV, 4))
end
if dedup_ms > 0 then
  redis.call('SET', KEYS[2], id, 'PX', dedup_ms)
end
redis.call('SADD', KEYS[3], ARGV[3])
return {id, 0}
