dofile(arg[1])
local function buf(s) return {length=function() return #s end, getBytes=function(_,a,n) return string.sub(s,a+1,a+n) end} end
local function hdrs(t) return {get=function(_,k) return t[k] end, remove=function(_,k) t[k]=nil end} end
local md_store = {}
local calls, responded = {}, nil
local function handle(h, body, chunks, ledger_status)
  return {
    headers=function() return hdrs(h) end,
    body=function() return body and buf(body) or nil end,
    bodyChunks=function() local i=0 return function() i=i+1 return chunks and chunks[i] and buf(chunks[i]) or nil end end,
    respond=function(_,hh,b) responded={hh,b} end,
    httpCall=function(_,c,hh,b,t,async) table.insert(calls,{hh[":path"],b,async}); return {[":status"]=ledger_status, ["retry-after"]="42"}, '{"error":"q"}' end,
    streamInfo=function() return {dynamicMetadata=function() return {
      set=function(_,ns,k,v) md_store[ns]=md_store[ns] or {}; md_store[ns][k]=v end,
      get=function(_,ns) return md_store[ns] end} end} end,
  }
end
-- 1) missing tenant
envoy_on_request(handle({}, nil, nil, "200")); assert(responded[1][":status"]=="401")
-- 2) allowed request, then streamed response with usage in final chunk
responded=nil
local reqh={["x-tenant-id"]="heavy-tenant", ["x-request-id"]="abc", authorization="Bearer client"}
envoy_on_request(handle(reqh, '{"model":"m","max_tokens":256,"messages":[{"content":"'..string.rep("x",4000)..'"}]}', nil, "200"))
assert(responded==nil and reqh.authorization==nil)
print("check path:", calls[1][1])
local sse = {'data: {"choices":[{"delta":{"content":"a b"}}]}\n\n','data: {"choices":[],"usage":{"prompt_tokens":1010,"completion_tokens":256,"total_tokens":1266}}\n\ndata: [DONE]\n\n'}
envoy_on_response(handle({[":status"]="200",["x-served-by"]="provider-b",["x-envoy-attempt-count"]="2"}, nil, sse, "200"))
print("record:", calls[2][2], "async=", tostring(calls[2][3]))
-- 3) stream without usage -> estimated
envoy_on_response(handle({[":status"]="200",["x-served-by"]="local-ollama",["x-envoy-attempt-count"]="3"}, nil, {sse[1], 'data: {"choices":[{"delta":{"content":"c"}}]}\n\ndata: [DONE]\n\n'}, "200"))
print("estimated:", calls[3][2])
-- 4) quota 429
md_store={}; responded=nil
envoy_on_request(handle({["x-tenant-id"]="normal-tenant"}, '{"max_tokens":10}', nil, "429"))
assert(responded[1][":status"]=="429" and responded[1]["retry-after"]=="42" and responded[1]["x-gateway-reject"]=="token-quota")
-- 5) ledger down -> fail closed
responded=nil; envoy_on_request(handle({["x-tenant-id"]="normal-tenant"}, nil, nil, nil)); assert(responded[1][":status"]=="503")
print("all lua checks passed")
