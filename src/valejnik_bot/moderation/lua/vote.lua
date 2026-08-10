-- KEYS[1] ticket hash   KEYS[2] votes hash   KEYS[3] queue pending list
-- ARGV[1] user_id  ARGV[2] option  ARGV[3] ttl_open  ARGV[4] ttl_closed
-- returns flat array: {status, action, winner, queued, c0, c1, ... c(n-1)}
local tk, vk, qk = KEYS[1], KEYS[2], KEYS[3]
local uid, opt = ARGV[1], tonumber(ARGV[2])
local ttl_open, ttl_closed = tonumber(ARGV[3]), tonumber(ARGV[4])

if redis.call('EXISTS', tk) == 0 then return {'gone', '', -1, 0} end
local state = redis.call('HGET', tk, 'state')
if state ~= 'open' then
  local w = tonumber(redis.call('HGET', tk, 'winner')) or -1
  local n = tonumber(redis.call('HGET', tk, 'nopts'))
  local res = {'closed', '', w, 0}
  for i = 0, n - 1 do res[#res + 1] = tonumber(redis.call('HGET', tk, 'c' .. i)) or 0 end
  return res
end

local n = tonumber(redis.call('HGET', tk, 'nopts'))
if opt == nil or opt < 0 or opt >= n then return {'badopt', '', -1, 0} end

local prev = redis.call('HGET', vk, uid)
local action
if prev ~= false and tonumber(prev) == opt then
  redis.call('HDEL', vk, uid); redis.call('HINCRBY', tk, 'c' .. opt, -1); action = 'unvote'
elseif prev ~= false then
  redis.call('HSET', vk, uid, opt)
  redis.call('HINCRBY', tk, 'c' .. tonumber(prev), -1)
  redis.call('HINCRBY', tk, 'c' .. opt, 1); action = 'revote'
else
  redis.call('HSET', vk, uid, opt); redis.call('HINCRBY', tk, 'c' .. opt, 1); action = 'vote'
end

local counts, thr = {}, tonumber(redis.call('HGET', tk, 'thr'))
local winner = -1
for i = 0, n - 1 do
  counts[i + 1] = tonumber(redis.call('HGET', tk, 'c' .. i)) or 0
  if winner < 0 and counts[i + 1] >= thr then winner = i end
end

local queued = 0
if winner >= 0 then
  redis.call('HSET', tk, 'state', 'closed', 'winner', winner)
  redis.call('DEL', vk)
  if winner == 0 then
    local payload = table.concat({redis.call('HGET', tk, 'file_id'),
      redis.call('HGET', tk, 'origin_chat'), redis.call('HGET', tk, 'origin_msg'),
      redis.call('HGET', tk, 'mod_chat'), redis.call('HGET', tk, 'mod_msg')}, '\31')
    redis.call('LPUSH', qk, payload); queued = 1
  end
  redis.call('EXPIRE', tk, ttl_closed)
else
  redis.call('EXPIRE', tk, ttl_open); redis.call('EXPIRE', vk, ttl_open)
end

local res = {'ok', action, winner, queued}
for i = 1, n do res[#res + 1] = counts[i] end
return res
