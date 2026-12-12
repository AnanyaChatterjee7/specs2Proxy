# Deploying Spec2Proxy to your AWS dev account

GitHub Actions does the deploy. It signs in to AWS with GitHub's OIDC token, so no AWS keys are
stored in GitHub. You do steps 1 to 4 once in the AWS and GitHub consoles. After that, every
deploy is one click (step 5).

What gets created: a VPC with public subnets only (no NAT gateway), two DynamoDB tables
(pay per request), an S3 bucket for specs, five Lambdas, an ECS cluster with a Fargate task
definition, two Step Functions state machines, an SNS topic for approvals, three placeholder
secrets, two ECR repositories (only the last 5 images are kept) and a monthly AWS Budget alert.

Rough cost while idle is ₹100 to ₹300 a month (mostly the three secrets and ECR storage). Each
test batch costs a few rupees of Fargate time.

## 1. Pick a region

Use one region for everything, for example **Asia Pacific (Mumbai) `ap-south-1`**. Switch to it in
the top-right of the AWS console before steps 2 and 4.

## 2. Create the GitHub deploy role (CloudFormation, one time)

1. Download `infra/bootstrap/github-oidc-role.yaml` from the `feat/aws-deploy` branch on GitHub
   (open the file, then **Download raw file**).
2. Check whether GitHub is already trusted: **IAM > Identity providers**. If
   `token.actions.githubusercontent.com` is listed, you'll set `CreateOidcProvider` to `false`
   below. Otherwise leave it as `true`.
3. **CloudFormation > Create stack > With new resources**, then **Upload a template file**, and choose the file.
4. Stack name: `spec2proxy-bootstrap`. Parameters:
   - `GitHubRepo`: `AnanyaChatterjee7/specs2Proxy` (already filled in)
   - `AllowedRefs`: leave `*`, so any branch of this repo can deploy. Use `ref:refs/heads/main`
     later to allow only `main`.
   - `CreateOidcProvider`: `true` or `false`, from step 2.
   - `StackNamePrefix`: leave `spec2proxy`.
5. Click Next twice. Tick **I acknowledge that AWS CloudFormation might create IAM resources with
   custom names**, then **Submit**. Wait for `CREATE_COMPLETE` (about a minute).
6. Open the **Outputs** tab and copy `DeployRoleArn` and `PermissionsBoundaryArn`.

The role trusts only `AnanyaChatterjee7/specs2Proxy`. It can only manage resources whose names start
with `spec2proxy`, and any role it creates is capped by the permissions boundary.

## 3. Add the repository variables (GitHub, one time)

In the repo: **Settings > Secrets and variables > Actions > Variables tab > New repository variable**.
These are variables, not secrets, because none of them is a credential.

| Name | Value |
|---|---|
| `AWS_ROLE_ARN` | `DeployRoleArn` from step 2 |
| `AWS_PERMISSIONS_BOUNDARY_ARN` | `PermissionsBoundaryArn` from step 2 |
| `AWS_REGION` | your region, e.g. `ap-south-1` |
| `APPROVAL_EMAIL` | who gets prod-approval emails: one address, or two separated by a comma |
| `BUDGET_EMAIL` | who gets budget alerts: one address, or two separated by a comma |

## 4. Make the workflow runnable

GitHub only shows **Run workflow** for workflows that are on the default branch (`main`). Merge
the `feat/aws-deploy` pull request into `main` once you've reviewed it. It contains the earlier
branches too. Until then, the workflow won't appear under the Actions tab.

## 5. Deploy

1. **Actions > deploy-aws > Run workflow**.
2. Leave the defaults for the first run:
   - `stack_name`: `spec2proxy-dev`
   - `pipeline_mode`: `aws-pilot`. The AWS side is real (Step Functions, Fargate, Lambda,
     DynamoDB). Kong, GitHub and the quality gates are stand-ins, so no other access is needed yet.
   - `run_test_batch`: on
   - `budget_limit`: `12` and `budget_currency`: `USD`, which is about ₹1,000. If your account is billed by
     **AWS India (AISPL)**, so your invoices are in rupees, choose `INR` with a limit of `1000`.
3. The `deploy` job runs the tests, builds both images, pushes them to ECR and runs `sam deploy`.
   It takes about 10 minutes the first time.
4. The `test-batch` job uploads the sample `orders` and `customers` specs. It runs them through
   DEV, QA and STAGE on Fargate, then stops at the approval gates (the API subscription
   approval, then the prod approval), so nothing is released. It
   passes when the log ends with `TEST BATCH PASSED`.

## Automatic deploys

After the first run, every merge into `main` deploys to `spec2proxy-dev` on its own, once
`spec2proxy-ci` passes. It uses the defaults (`aws-pilot`, test batch on, $12 budget). Use
**Run workflow** when you want different inputs. To turn automatic deploys off, remove the
`workflow_run` trigger from `.github/workflows/deploy-aws.yml`.

## 6. Confirm two emails

- **AWS Notification - Subscription Confirmation** (SNS) goes to each `APPROVAL_EMAIL` address.
  Each one must click **Confirm subscription**, or approval notifications won't arrive there. The test batch sends one
  approval email per run.
- Budget alerts need no confirmation. They arrive at 50% and 100% of the budget, and when the
  forecast goes over it.

## Pipeline modes on AWS

- **aws-kong** (the default for dev): real Kong OSS deploys. Each Fargate task starts its own
  throwaway Kong 3.9 gateways for dev, qa, stage and prod, plus Postgres, as sidecar
  containers on the task's localhost (`KongStepTask`). The pipeline runs real `deck gateway
  sync` and real smoke tests (401 / 403 / spec-valid 200 with mock Entra tokens) against
  them. The gateways live only as long as the task, so nothing runs or costs between
  batches. GitHub, the provider agent and the quality gates are stand-ins.
- **aws-pilot**: the same AWS orchestration with Kong as a stand-in too.
- **aws**: everything real (below).

Kong logs are in the step log group, streams starting with `kong/`.

## Calling a real gateway yourself: demo-gateway

In aws-kong mode the gateways live inside each pipeline task and only answer on its
localhost. The Finalize output lists each API's gateway URLs per environment, with
`reachable_after_run: false`. To call a Kong gateway yourself:

1. Open https://checkip.amazonaws.com and copy your IP address.
2. Actions > **demo-gateway** > Run workflow. Paste the address, pick how many minutes (default 60).
3. After about 3 minutes the run summary shows the gateway address and PowerShell calls:
   no token gives 401, a token without the API's role gives 403, and a valid token gives 200.

The workflow starts one task with the orders and customers APIs deployed by the pipeline.
It opens ports 8443 (dev gateway), 8643 (stage gateway) and 8765 (mock issuer) to your address only, and the address is
never printed. When the time is up, the task stops and the ports are closed again. A
cancelled run cleans up the same way. It costs about 0.10 USD an hour.

The first time, update the bootstrap stack (step 2, **spec2proxy**) so the deploy role may
open and close those ports. It may do that only on the demo's security group.

## Later: switching on the real integrations

In **Secrets Manager**, replace `REPLACE_ME` in `spec2proxy/github-token`,
`spec2proxy/konnect-token` and `spec2proxy/anthropic-api-key` (use **Retrieve secret value**, then **Edit**).
Fill in the placeholders in `config/spec2proxy.yaml` too. Then run the workflow with
`pipeline_mode: aws`. The Kong gateways must be reachable from the internet, because the
Fargate tasks have no private network path.

## Cost brake: the budget stop

The budget emails at 50% and 100% of the limit, and when the forecast passes 100%. Emails alone
stop nothing, so the stack also has a **budget stop**: when actual spend reaches 100%, AWS Budgets
attaches the `spec2proxy-dev-budget-deny` policy (deny everything) to every role the stack runs
as. Lambdas, Step Functions and Fargate tasks then fail instead of spending. Nothing is deleted.

- Billing data lags by roughly 8 to 24 hours, so the stop limits further spend; it can't undo
  spend already made. AWS has no hard spending cap.
- To resume: **Billing and Cost Management > Budgets > spec2proxy-dev-monthly > Actions**, select
  the action and choose **Reverse**. Or raise the budget and run deploy-aws.
- It uses the `spec2proxy-budget-action` role from the bootstrap stack. To switch it off, deploy
  with the template parameter `BudgetStopAction=false`.

## Turning it off: teardown-aws

**Actions > teardown-aws > Run workflow**, enter the stack name (`spec2proxy-dev`) twice, and run.
It never runs on its own. It empties the spec bucket, lifts a fired budget stop, and deletes the
stack: state machines, Lambdas, VPC, tables, topic and budget. Cost drops to about zero.

It keeps the bootstrap stack (free) and the ECR images (cents). Run deploy-aws to bring everything
back in about 10 minutes; stored specs and audit records are lost.

## Removing everything

1. Run **teardown-aws** (above) to delete `spec2proxy-dev`.
2. **CloudFormation**: delete the bootstrap stack (`spec2proxy`).
3. **ECR**: delete the `spec2proxy-step-runner` and `spec2proxy-lambda` repositories.
4. **Secrets Manager**: the three secrets are scheduled for deletion and disappear after 7 to 30 days.
   You aren't charged while they're pending deletion.
5. **CloudFormation**: optionally delete `aws-sam-cli-managed-default`, after emptying its bucket.

## If something fails

- **"Not authorized to perform sts:AssumeRoleWithWebIdentity"**: `AWS_ROLE_ARN` is wrong, or the
  run is from a fork or another repo. Check `AllowedRefs` in the bootstrap stack.
- **`sam deploy` "is not authorized to perform …"**: the deploy role is missing a permission. The
  message names the action. Update `infra/bootstrap/github-oidc-role.yaml` and update the
  bootstrap stack with it.
- **Test batch fails**: the job prints each API's failed step. The full logs are in CloudWatch, in
  the log group named in the stack outputs (`StepLogGroup`), and in the Step Functions console.
