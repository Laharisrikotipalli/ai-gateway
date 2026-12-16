-- token_meter.lua — tenant identification + token metering for the AI gateway.
--
-- Request path : require X-Tenant-Id, strip client credentials, estimate tokens
--                (body bytes/4 + max_tokens) and ask the ledger to reserve them.
--                Ledger 429 => immediate 429 to the client (never reaches a provider).
-- Response path: stream body chunks through untouched, keep a rolling tail, parse
--                the OpenAI `usage` object (non-stream JSON or final SSE chunk) and
--                settle actual usage asynchronously. If a backend omits usage in a
--                stream, fall back to an estimate (flagged estimated=true).

local LEDGER_CLUSTER = "quota_service"
local LEDGER_AUTHORITY = "quota"
local CHECK_TIMEOUT_MS = 2000
local NS = "gateway.token_meter"
local TAIL_BYTES = 16384

local function last_number(s, key)
  local v = nil
  for n in string.gmatch(s, '"' .. key .. '"%s*:%s*(%d+)') do v = n end
  return tonumber(v)
end

local function json_error(status, code, message)
  return '{"error":{"message":"' .. message .. '","type":"gateway_error","code":"' .. code .. '","status":' .. status .. '}}'
end

function envoy_on_request(h)
  local headers = h:headers()
  local tenant = headers:get("x-tenant-id")
  if tenant == nil or tenant == "" then
    h:respond({[":status"] = "401", ["content-type"] = "application/json", ["x-gateway-reject"] = "no-tenant"},
      json_error(401, "tenant_required", "missing x-tenant-id header"))
    return
  end
  if string.match(tenant, "^[%w%-_]+$") == nil then
    h:respond({[":status"] = "400", ["content-type"] = "application/json", ["x-gateway-reject"] = "bad-tenant"},
      json_error(400, "bad_tenant", "x-tenant-id must be [A-Za-z0-9_-]"))
    return
  end
  -- Client credentials never travel upstream; provider keys are injected per cluster.
  headers:remove("authorization")

  local rid = headers:get("x-request-id") or ""
  local body_len, max_out = 0, 256
  local body = h:body()
  if body ~= nil then
    body_len = body:length()
    if body_len > 0 then
      local raw = body:getBytes(0, body_len)
      local mt = string.match(raw, '"max_tokens"%s*:%s*(%d+)') or string.match(raw, '"max_completion_tokens"%s*:%s*(%d+)')
      if mt ~= nil then max_out = tonumber(mt) end
    end
  end
  local est = math.floor(body_len / 4) + max_out

  local rh, rb = h:httpCall(LEDGER_CLUSTER, {
      [":method"] = "POST",
      [":path"] = "/v1/check?tenant=" .. tenant .. "&est=" .. est .. "&rid=" .. rid,
      [":authority"] = LEDGER_AUTHORITY,
      ["content-length"] = "0"
    }, "", CHECK_TIMEOUT_MS)
  local status = rh and rh[":status"] or nil

  if status == "429" then
    h:respond({[":status"] = "429", ["content-type"] = "application/json",
               ["retry-after"] = rh["retry-after"] or "60", ["x-gateway-reject"] = "token-quota"},
      rb or json_error(429, "token_quota_exceeded", "token quota exhausted"))
    return
  elseif status == "403" then
    h:respond({[":status"] = "403", ["content-type"] = "application/json", ["x-gateway-reject"] = "unknown-tenant"},
      rb or json_error(403, "unknown_tenant", "unknown tenant"))
    return
  elseif status ~= "200" then
    -- Fail closed: an unmetered request is an uncontrolled cost.
    h:respond({[":status"] = "503", ["content-type"] = "application/json", ["x-gateway-reject"] = "ledger-unavailable"},
      json_error(503, "ledger_unavailable", "token ledger unavailable"))
    return
  end

  local md = h:streamInfo():dynamicMetadata()
  md:set(NS, "tenant", tenant)
  md:set(NS, "rid", rid)
  md:set(NS, "body_len", tostring(body_len))
end

function envoy_on_response(h)
  local md = h:streamInfo():dynamicMetadata():get(NS)
  if md == nil or md["tenant"] == nil then return end

  local headers = h:headers()
  local status = tonumber(headers:get(":status") or "0") or 0
  local backend = headers:get("x-served-by") or "none"
  local attempts = tonumber(headers:get("x-envoy-attempt-count") or "1") or 1

  local tail, deltas = "", 0
  for chunk in h:bodyChunks() do
    local n = chunk:length()
    if n > 0 then
      local s = chunk:getBytes(0, n)
      local _, c = string.gsub(s, '"delta"', "")
      deltas = deltas + c
      tail = string.sub(tail .. s, -TAIL_BYTES)
    end
  end

  local p = last_number(tail, "prompt_tokens")
  local c = last_number(tail, "completion_tokens")
  local estimated = "false"
  if status == 200 and (p == nil or c == nil) then
    estimated = "true"
    if p == nil then p = math.floor((tonumber(md["body_len"]) or 0) / 4) end
    if c == nil then c = math.max(deltas - 1, 0) end
  end
  if status ~= 200 then p, c = 0, 0 end

  local payload = '{"rid":"' .. (md["rid"] or "") .. '","tenant":"' .. md["tenant"] ..
    '","backend":"' .. backend .. '","status":' .. status .. ',"attempts":' .. attempts ..
    ',"prompt_tokens":' .. (p or 0) .. ',"completion_tokens":' .. (c or 0) ..
    ',"estimated":' .. estimated .. '}'

  h:httpCall(LEDGER_CLUSTER, {
      [":method"] = "POST",
      [":path"] = "/v1/record",
      [":authority"] = LEDGER_AUTHORITY,
      ["content-type"] = "application/json"
    }, payload, 1000, true)
end
