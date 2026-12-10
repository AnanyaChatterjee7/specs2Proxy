-- spec2proxy-claims: audience, issuer and role checks for Kong OSS.
-- Runs after the bundled `jwt` plugin (which checks the RS256 signature, exp and nbf).
local typedefs = require "kong.db.schema.typedefs"

return {
  name = "spec2proxy-claims",
  fields = {
    { consumer = typedefs.no_consumer },
    { protocols = typedefs.protocols_http },
    { config = {
        type = "record",
        fields = {
          -- Accepted `iss` values. Empty strings are ignored (an unset deploy-time value).
          { allowed_issuers = { type = "array", required = true, elements = { type = "string" } } },
          -- Accepted `aud` values. No non-empty value = audience not checked.
          { audiences = { type = "array", default = {}, elements = { type = "string" } } },
          -- Claim that carries roles/scopes: `roles` (Entra app roles), `scp`, `scope`.
          { roles_claim = { type = "string", default = "roles", required = true } },
          -- Every one of these must be present in roles_claim (else 403).
          { required_roles = { type = "array", default = {}, elements = { type = "string" } } },
        },
    } },
  },
}
