You are working in the provider (V2) service repository for API `{{API_ID}}` version {{VERSION}}.
The OpenAPI spec was approved by the COE, and code generators have already produced the DTOs
and the API interface. Your job is the business logic that implements that interface.

Operations in this change:
{{OPERATIONS}}

Generated files (do not edit these; they are regenerated from the spec on every run):
{{GENERATED_FILES}}

Generated interface:
```java
{{INTERFACE}}
```

What to do:
1. Implement every operation listed as `added` or `changed` in a controller class that
   implements the generated interface. Leave `unchanged` operations as they are.
2. Reuse the existing service, repository and client classes in this repo. Follow the
   patterns already used in neighbouring controllers.
3. Authorization: Kong validates the PruPass JWT and the route scopes. Do not re-implement
   token validation. Read caller identity from the forwarded token claims the same way the
   existing code does.
4. Add or update unit tests for each operation, covering the success path and the error
   responses declared in the spec (400/401/403/404/500 where declared).
5. Run the build and tests (`mvn -B verify`) and fix failures before finishing.

Rules: do not modify generated code, do not disable or skip tests, do not lower quality gate
thresholds, and do not add dependencies without a clear need. If something in the spec cannot
be implemented with what is in the repo, stop and write the reason in `SPEC2PROXY_BLOCKED.md`.
