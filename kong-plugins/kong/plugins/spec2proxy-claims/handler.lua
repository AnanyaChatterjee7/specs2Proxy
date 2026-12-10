-- spec2proxy-claims handler. See schema.lua.
-- 401 = token is not for this API (wrong iss/aud); 403 = valid token without the required roles.
local jwt_parser = require "kong.plugins.jwt.jwt_parser"

local Claims = {
  PRIORITY = 1440,  -- just after jwt (1450), before rate limiting and the proxy
  VERSION = "0.1.0",
}

local function non_empty(list)
  local out = {}
  for _, v in ipairs(list or {}) do
    if type(v) == "string" and v ~= "" then out[#out + 1] = v end
  end
  return out
end

local function as_set(value)
  local set = {}
  if type(value) == "string" then
    for item in value:gmatch("%S+") do set[item] = true end
  elseif type(value) == "table" then
    for _, item in ipairs(value) do
      if type(item) == "string" then set[item] = true end
    end
  end
  return set
end

local function deny(status, code, message, err)
  local challenge = 'Bearer error="' .. err .. '"'
  return kong.response.exit(status, { code = code, message = message },
                            { ["WWW-Authenticate"] = challenge })
end

function Claims:access(conf)
  local token = kong.ctx.shared.authenticated_jwt_token
  if not token then
    return deny(401, "UNAUTHORIZED", "missing or unverified bearer token", "invalid_token")
  end
  local jwt, err = jwt_parser:new(token)
  if not jwt then
    return deny(401, "UNAUTHORIZED", "bad token: " .. tostring(err), "invalid_token")
  end
  local claims = jwt.claims

  local issuers = as_set(non_empty(conf.allowed_issuers))
  if not issuers[claims.iss or ""] then
    return deny(401, "UNAUTHORIZED", "token issuer is not accepted", "invalid_token")
  end

  local audiences = non_empty(conf.audiences)
  if #audiences > 0 then
    local got = as_set(claims.aud)
    local ok = false
    for _, a in ipairs(audiences) do
      if got[a] then ok = true break end
    end
    if not ok then
      return deny(401, "UNAUTHORIZED", "token audience is not accepted", "invalid_token")
    end
  end

  local granted = as_set(claims[conf.roles_claim])
  local missing = {}
  for _, role in ipairs(non_empty(conf.required_roles)) do
    if not granted[role] then missing[#missing + 1] = role end
  end
  if #missing > 0 then
    return deny(403, "FORBIDDEN", "token lacks required " .. conf.roles_claim .. ": " ..
                table.concat(missing, " "), "insufficient_scope")
  end
end

return Claims
