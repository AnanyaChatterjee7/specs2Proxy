# Spec2Proxy

Spec2Proxy is a self-service accelerator for moving APIs from Apigee to Kong. It takes an approved OpenAPI spec and produces a secured, tested Kong proxy plus the provider code, with two human gates after STAGE: the API subscription approval (an Associate Director or Director) and then the prod approval (the API Owner).

```
spec PR ──► spec checks ──► change manifest ──┬─► gateway track ──┐
            (COE, PruPass,                     │   decK once for   │
             breaking changes)                 │   all envs, policy│
               │ fail                          │   gates, gateway  ├─► contract ─► DEV ─► QA ─► STAGE ─► evidence
               ▼                               │   repo commit     │    tests                               pack
     Claude explains, back to author           └─► provider track ─┘                                         │
                                                   codegen, Claude                                            ▼
                                                   agent PR, quality      API subscription approval (AD / Director)
                                                   gates (≤2 fix retries) ─► prod approval (API Owner), each one per
                                                                          batch, 24h timeout → backup ─► flag
                                                                          5%→100%, auto-rollback on smoke failure
```

## Batch runs

- Up to **50 APIs per batch**. Larger inputs are split into several batches.
- **10 APIs run in parallel**. This is `batch.parallelism` locally and `MaxConcurrency` in Step Functions.
- **A failed API never blocks the batch.** Each API runs on its own, and its failure is recorded rather than raised.
- **Failed steps retry from that step.** Each step is recorded in the state DB once it finishes, so a retry skips the steps that already passed. If the provider track fails, the gateway track is not redone.
- **One API subscription approval per batch** first, by an Associate Director or Director from `approval.subscription.approvers`, grouped by approver. Only people listed there at an allowed level (`allowed_levels`) can decide it. If nobody answers within its `timeout_hours`, the backup Director is asked. A rejected API stops there.
- **Then one prod approval per batch**, grouped by API Owner if a batch mixes owners. If the owner hasn't answered within `approval.timeout_hours`, the request goes to the backup approver. APIs that pass after a retry get a follow-up approval that covers only those APIs.
- **Every step, Claude call and approval is written to the audit log.**

## Where Claude is used (4 jobs)

| Job | Where | How |
|---|---|---|
| Explain spec failures | spec checks | Messages API, written for the spec author (`prompts/explain_spec_failures.md`) |
| Provider changes | provider track | Claude Code headless in CI, from a brief (`prompts/provider_change.md`) |
| Fix failures | provider track | Writes a fix brief from the gate output, then re-runs the agent. Max 2 retries |
| Evidence summary | evidence pack | Writes the one-page summary for the API Owner (`prompts/evidence_summary.md`) |

The model is `claude-opus-5-5`, with adaptive thinking and server-side refusal fallback. If no Anthropic credentials are set, an offline stand-in is used, so local runs and tests need no API key.

## Run it locally (dry run: no Kong, GitHub, AWS or Claude needed)

```bash
pip install -e ".[dev]"
spec2proxy check samples/specs/orders.yaml --baseline samples/baselines/orders.yaml
spec2proxy check samples/specs/payments.yaml --explain        # failing spec + explanation
spec2proxy generate samples/specs/orders.yaml                  # decK config
spec2proxy batch run samples/specs --baseline-dir samples/baselines
spec2proxy batch status <batch_id>
spec2proxy batch approve <batch_id> --by ad-commerce@example.com          # gate 1: subscription (AD / Director)
spec2proxy batch approve <batch_id> --by director-api-platform@example.com
spec2proxy batch approve <batch_id> --by orders-owner@example.com         # gate 2: prod (API Owner)
spec2proxy batch retry <batch_id> --api payments               # after fixing the spec
pytest -q
```

In a dry run, these parts are real: spec checks, the manifest, decK generation, policy gates, gateway repo commits (a local git repo under `.work/`), Java codegen, contract checks, the state DB (SQLite), evidence and approvals. Simulated: the decK sync, the CI agent, quality gate commands, smoke tests and the traffic flag.

The sample batch contains four specs:
- `orders` and `customers` pass.
- `payments` breaks COE and PruPass rules.
- `accounts` has breaking changes without a new major version.

## Real Kong gateways (Kong OSS, no license, no Docker Desktop)

`--mode kong-live` with `config/spec2proxy.kong-oss-local.yaml` makes the DEV, QA and STAGE deploys and smoke tests real. Each deploy runs `deck gateway validate`, `diff` and `sync --select-tag` against a real Kong 3.9 OSS gateway. Each smoke test then calls that gateway with real PruPass tokens from the mock Entra issuer. The provider track (CI agent, quality gates) and the prod traffic flag are still simulated in this mode.

```bash
infra/kong-local/e2e.sh        # everything below, plus key rotation, with PASS/FAIL per check
```

Or step by step (any Linux host with Docker, a CI runner or a cloud workspace):

```bash
infra/kong-local/up.sh                              # Kong OSS x3: dev :8443, qa :8543, stage :8643 (admin :8001/:8101/:8201)
spec2proxy mock-entra &                             # mock Entra ID issuer on :8765
spec2proxy mock-upstream samples/specs &            # spec-shaped provider stand-in on :8780
export SPEC2PROXY_LOCAL_PRUPASS_TEST_CLIENT='{"client_id": "spec2proxy-test-client", "client_secret": "mock-secret-change-me"}'
export SPEC2PROXY_LOCAL_PRUPASS_NOROLE_CLIENT='{"client_id": "spec2proxy-norole-client", "client_secret": "mock-norole-secret"}'
spec2proxy --mode kong-live --config config/spec2proxy.kong-oss-local.yaml batch run samples/specs --baseline-dir samples/baselines
```

How PruPass tokens are checked on Kong OSS, which has no `openid-connect`:

| Check | Done by | Failure |
|---|---|---|
| RS256 signature, `exp`, `nbf` | bundled `jwt` plugin. The key is looked up by the token header's `kid`, and only the `Authorization` header is read | 401 |
| `iss` and `aud` | `spec2proxy-claims`, a small custom plugin (`kong-plugins/`) | 401 |
| required roles/scopes (Entra `roles`) | `spec2proxy-claims` | 403 |

- **JWKS sync** (`spec2proxy jwks-sync --env stage`) reads the issuer's discovery document and JWKS. It writes each RS256 signing key as a `jwt_secret` keyed by `kid` on one consumer per issuer, then runs `deck gateway sync` scoped to that consumer's tag. Several keys can be live at once, so a key rotation needs no downtime. Keys that leave the JWKS are removed. An empty key set is refused. The deployer runs the sync before each environment's deploys. Also run it on a schedule (hourly is plenty for Entra) so a rotation between deploys is picked up.
- **Smoke tests** check, for each read operation: no token gives 401, a token without the route's roles gives 403 (when the environment sets `negative_test_client_secret`), and the test client's token gives a status and body that match the spec.
- **Why Postgres and not DB-less:** DB-less Kong rejects Admin API writes (HTTP 405), so `deck gateway sync --select-tag` (one API at a time, others untouched) can't run against it. Konnect control planes and DB-backed Kong both accept it.
- **Moving to real Entra:** set the environment's `issuer` to `entra` and fill in the tenant values. Nothing in the gateway changes.
- **Moving to Konnect or Enterprise:** use the base config (`auth_plugin: openid-connect`). The generator and policy gates switch to the single `openid-connect` plugin.

## Layout

| Path | What |
|---|---|
| `src/spec2proxy/spec/` | Loader, COE / PruPass / breaking-change checks, change manifest |
| `src/spec2proxy/gateway/` | decK generator (env values filled at deploy time), policy gates, gateway repo commits |
| `src/spec2proxy/provider/` | DTO and interface generator, CI agent dispatcher, quality gates |
| `src/spec2proxy/contract/` | Static contract (gateway and provider match the spec), live contract (PruPass token, 401 without token, JSON schema) |
| `src/spec2proxy/deploy/` | decK deploy per environment (with JWKS sync on Kong OSS), smoke tests (401/403/2xx), upstream stand-in, progressive prod release with rollback |
| `src/spec2proxy/auth/jwks_sync.py` | Kong OSS: issuer JWKS -> `jwt_secrets` by `kid` (decK file + scoped sync) |
| `kong-plugins/` | `spec2proxy-claims` Kong plugin (Lua): issuer, audience and role checks after `jwt` |
| `infra/kong-local/` | Kong 3.9 OSS for dev/qa/stage in Docker (`up.sh`, `down.sh`), and `e2e.sh`, the end-to-end proof |
| `src/spec2proxy/orchestrator/` | Per-API pipeline and the batch runner |
| `src/spec2proxy/auth/token_helper.py` | Fetches PruPass test JWTs per environment (ForgeRock or Entra, client credentials) |
| `src/spec2proxy/state/store.py` | State DB: SQLite locally, DynamoDB in AWS, plus the audit log |
| `src/spec2proxy/handlers/` | Lambda handlers for Step Functions (approval task token, decisions) |
| `infra/` | SAM template, Step Functions definitions (`build_asl.py` generates the JSON) |
| `ci/github/` | Workflows to copy into the spec repo (`spec-pr.yml`) and the provider repo (`provider-agent.yml`) |
| `config/spec2proxy.yaml` | All settings. Anything marked `PLACEHOLDER` needs a real value |
| `rules/coe_rules.yaml` | COE rule catalogue, signed off once in Phase 0 |

## Deploying to AWS

`.github/workflows/deploy-aws.yml` deploys the stack to an AWS account through GitHub OIDC (no stored keys), with a post-deploy test batch. The one-time console steps are in [docs/AWS_SETUP.md](docs/AWS_SETUP.md). `PipelineMode=aws-pilot` runs the real AWS orchestration with stand-ins for Kong, GitHub and the quality gates.

## AWS shape

- **Batch state machine:**
  1. List the APIs in the batch.
  2. Map over them, the whole batch (up to 50) at once with failures tolerated. Each API runs as a child execution: one Fargate task that runs all of its steps.
  3. Wait for the API subscription approval (Associate Director / Director) with a task token and a 24h timeout. On timeout, wait for the backup Director.
  4. Wait for the prod approval (API Owners) the same way.
  5. Map over the approved APIs and release them, all at once.
  6. Finalize.
- **API state machine:** one ECS Fargate task per step (`spec2proxy step ...`), with the gateway and provider tracks in a Parallel state. Re-running a failed API starts a new execution, and steps that are already done exit at once.
- **Data:** state and audit in DynamoDB. Specs in S3. Secrets (GitHub, Konnect, Anthropic and PruPass test clients) in Secrets Manager.

## Phase 0: Apigee to OAS (draft specs for COE review)

The batch pipeline starts from a COE-agreed OpenAPI spec. For APIs that only exist as Apigee proxies, `spec2proxy apigee import` produces the draft:

```
spec2proxy apigee import payments-v1 --from-dir samples/apigee \
    --traces samples/apigee/payments-v1.traces.json --owner payments-owner@example.com --out drafts
```

1. **Existing spec first.** If API hub or the spec store has a spec (locally `<proxy>.spec.yaml`), it is used as is and checked against the proxy. The review report lists the drift: operations the proxy serves that the spec lacks, and the other way round, plus base path mismatches.
2. **Otherwise from the proxy bundle.** The ProxyEndpoint base path and conditional flows give paths and methods. OAuthV2, VerifyJWT and VerifyAPIKey give the PruPass security and scopes. TargetEndpoints are kept in `x-apigee.targets`. Every policy is recorded per operation in `x-apigee-policies` with its Kong mapping (Quota and SpikeArrest to `rate-limiting`, AssignMessage to `request-transformer`/`response-transformer`, CORS, ResponseCache to `proxy-cache`), or a note when it needs a person (JavaScript, callouts, API keys).
3. **Schemas from trace samples.** Request and response bodies, path parameter formats and query parameters are inferred from Apigee debug samples, since the bundle has no bodies.
4. **Claude fills text gaps** (summaries, descriptions, scope descriptions) to COE rules. It can't change paths, operationIds, scopes or security.
5. **Spec checks run on the draft**, and the output is `<api>.yaml` plus `<api>.review.md`. The report lists every guessed value, the flows that couldn't be converted (OR conditions, JavaRegex paths, `**`) and the policy mapping. Once the COE signs it off, the spec goes into `spec2proxy batch run`.

Choices made for safety: Apigee paths are kept exactly as served, even when they break a COE naming rule, because consumers already call them. A route with no authentication in Apigee is still PruPass-protected in the draft, with a placeholder scope, until the COE marks it public. `x-api-owner` is never guessed.

The management API client (`apigee/mgmt.py`) covers Apigee X/hybrid, Edge and API hub, but hasn't been run against a real org yet. Tests and local runs use a folder of exported bundles (`apigee.source: local`). The sample bundle is in `samples/apigee/payments-v1/`.

## PruPass with Microsoft Entra ID

Entra-issued PruPass tokens are standard Entra ID (Azure AD) OAuth2 access tokens:

- **Getting a test token:** the token helper uses the client-credentials flow against `https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token` with `scope=<API app ID URI>/.default`.
- **What Kong checks:** Kong's `openid-connect` plugin loads the tenant's discovery document and verifies the signature against the tenant JWKS. It then checks `iss`, `aud` and the route's required scopes.
- **v2 tokens:** `iss = https://login.microsoftonline.com/{tenant}/v2.0` and `aud = API app client ID`. This needs `requestedAccessTokenVersion: 2` in the API app manifest.
- **v1 tokens:** if the manifest is left as it is, tokens are v1, with `iss = https://sts.windows.net/{tenant}/` and `aud = app ID URI`. Set `token_version: 1` in that case.
- **Scopes:** app-only tokens carry permissions in `roles`, so each spec scope maps to an app role on the API app registration. The test client must be granted those roles. Set `scopes_claim: scp` if routes are called with user (delegated) tokens instead.
- **Per environment:** `environments[].issuer_settings` can override any of these per environment, for example a separate non-prod tenant.

### Mock Entra issuer (pilot)

Until the real tenant and app registrations exist, `stage` uses the `entra-mock` issuer. It's a small local service that behaves like Entra ID for the client-credentials flow:

```
pip install -e ".[mock-entra]"
spec2proxy mock-entra --port 8765            # add --host 0.0.0.0 if Kong runs in Docker
```

- It serves `/{tenant}/v2.0/.well-known/openid-configuration`, the JWKS at `/{tenant}/discovery/v2.0/keys` and `/{tenant}/oauth2/v2.0/token`.
- Tokens are RS256 JWTs shaped like Entra v2 app-only tokens: real-form `iss` (`https://login.microsoftonline.com/{tenant}/v2.0`), `aud`, `tid`, `azp`, `oid`, `sub`, `roles`, `ver`. So Kong does real signature, issuer, audience and role checks.
- Test clients and their app roles are in `config/mock_entra_clients.yaml`. The token helper reads the same client from its test-client secret (locally `SPEC2PROXY_STAGE_PRUPASS_TEST_CLIENT`).
- The signing key is kept in `.work/mock-entra-key.pem`, so Kong's cached JWKS still matches after a restart.
- `spec2proxy mock-entra --mint spec2proxy-test-client --roles orders.read` prints one token for manual calls.
- **Switching to real Entra is config only:** change the environment's `issuer: entra-mock` to `issuer: entra`. The only difference between the two blocks is `authority`. A mock issuer is refused for `prod` (`prupass.mock_issuer_forbidden_envs`).
- **What it can't catch:** problems in the real tenant, such as app registrations, app role assignments, consent and the token version set in the API app manifest.

## Placeholders to confirm

- **Kong:** Konnect or Enterprise is assumed, because of the `openid-connect` plugin. On OSS, set `kong.auth_plugin: jwt`.
- **Provider stack:** Java 21 + Spring Boot 3, with openapi-generator.
- **CI:** GitHub Actions.
- **Quality gates:** Maven, Sonar, Trivy and Semgrep commands.
- **PruPass:** the ForgeRock realm URLs, and for Entra the tenant ID, the API app ID URI and client ID, and the token version.
- **Environments:** Kong admin and Konnect control planes, upstream URL templates, and the gateway URL used for smoke tests.
- **Prod traffic flag:** the provider (`release.flag_provider`). Right now it is an in-memory stand-in.
- **Approver:** the subscription approvers (Associate Directors and Directors, and which APIs each covers) and their backup, the default backup approver, and the approval UI/API that calls `decide`. The approver's identity must come from the auth layer.
- **AWS:** region, networking and IAM, which need tightening in `infra/template.yaml`. The evidence pack is still written to local disk and should go to S3 in AWS mode.
