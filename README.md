# NovaPay agents

A governance agent (FinOps lead) and an on-call agent for a fictional fintech, NovaPay, built for the AI Agents
course final projects. Everything runs on a seeded mock environment with planted problems and an answer key, so
results can be measured. Mock prices are not AWS list prices.

**Work in progress.** Done: the mock environment, its optional AWS Emulator mode, and the MCP server with
guardrails (below). The on-call agent's first slice has a baseline score, and it's low (below). The governance agent
comes later.

![architecture](docs/architecture.png)

## The mock estate

`python -m novapay_agents.generate` writes the estate with a fixed seed:

- **Inventory:** 15 resources (7 EC2, 2 RDS, 3 EBS, 1 NAT gateway, 2 S3 buckets) in `ca-central-1`.
- **Costs:** 30 days of daily FOCUS-style cost rows, plus team budgets and commitments.
- **Operations data:** 14 days of hourly metrics and 31 log events.
- **Security and state:** a security snapshot and Terraform state.

The answer key lists 12 governance findings, 3 incidents and 3 decoys, which look suspicious but are fine. It's
written to `data/answer_key/`, outside the folder the agents read.

## Two sources, same shapes

| Source | What it is | Use it for |
|---|---|---|
| JSON (default) | `data/novapay/*.json` | tests, fast runs, no Docker |
| AWS Emulator (optional) | the same estate, built through real AWS APIs in [AWS Emulator](https://github.com/aws/aws-emulator) on this machine | checking that tools work against AWS-shaped APIs, with no AWS account |

`novapay_agents.aws_env` seeds the emulator and reads it back in the same shapes as the JSON files, so agent
tools can take either source.

| Mock data | Where it lives in the emulator |
|---|---|
| EC2 instances, EBS volumes, security groups, NAT gateway | EC2 API, in one VPC and subnet |
| RDS instances | RDS API |
| S3 buckets: tags, encryption, public access | S3 API: bucket tags, default encryption, public access block, bucket policy |
| Hourly metrics | CloudWatch, custom namespace `NovaPay/Mock` |
| Logs | CloudWatch Logs group `/novapay/app`, one stream per source |
| On-call wiring (emulator only) | SNS topic `novapay-oncall` and one alarm on checkout p95 latency |
| Time shift (see below) | SSM parameter `/novapay/seed/time-shift-hours` |

Costs, budgets, commitments and Terraform state stay in JSON: billing data can't be emulated.

### Measured round trip

AWS Emulator 1.0.338 in Docker (colima) on an Apple M4 laptop, 2026-11-13. The seed is read back and compared
item by item with the JSON (`aws_env check`):

| Check | Matched |
|---|---|
| Inventory resources | 15 / 15 |
| Security groups (rules and attachments) | 3 / 3 |
| S3 buckets (public read, encryption) | 2 / 2 |
| Instance metadata settings (IMDS) | 4 / 4 |
| Metric data points | 10,416 / 10,416 |
| Log events | 31 / 31 |

Seeding took 1.7 s and the check took 0.5 s (wall clock, one run each).

### What failed along the way

- **CloudWatch rejected the first seed.** Like AWS, it only accepts data points from the last two weeks, and the
  mock window is in October. The seed now moves every metric and log timestamp forward by a whole number of hours
  and stores that number in SSM; reading back moves them back. Hour-of-day patterns, like the nightly batch, keep
  their original times when read through `read_back`. Viewed directly in CloudWatch, they're shifted.
- **The first read-back lost every metric point** (0 / 10,416). Hourly buckets start at the query's start time,
  which wasn't on a whole hour, so every timestamp came back 35 minutes off. The query now starts on the hour.
- **AWS doesn't allow security group names starting with `sg-`**, so `sg-web` is the group `novapay-web` with a
  `Name` tag of `sg-web`.
- **One PutLogEvents batch can't span more than 24 hours.** Logs are sent in day-sized batches.

### Modelling choices to know about

- **The mock attaches an EBS volume to an RDS database** (`vol-0c3` to `db-01`), which AWS doesn't allow. In the
  emulator it's an unattached volume tagged `novapay:attached-to=db-01`, and `read_back` reports it as in use.
- **S3 bucket sizes** (used for storage costs) are kept in a `novapay:size-gb` tag.
- **Instances the mock gives no IMDS setting get IMDSv2 required,** so the emulator doesn't add IMDSv1 findings
  that the answer key doesn't have.
- **Instance root volumes** that the emulator creates are left out of the inventory, as in the mock.

### Limits of the emulator

- **It doesn't evaluate IAM.** Nothing here proves least privilege or that a tool is read-only; that has to be
  tested another way.
- **One Region and one account, in memory.** Restart the container before seeding again. It has no reset API.
- **Fidelity varies by service.** AWS publishes conformance scores with each release (`scores.json.gz` on the
  [releases page](https://github.com/aws/aws-emulator/releases)). For v1.0.338, the release used here:

| Service | Scored tests passed, whole service | Test steps that call the operations this repo uses |
|---|---|---|
| EC2 | 770 / 1,731 (44%) | 715 / 882 (81%) |
| RDS | 240 / 482 (50%) | 25 / 31 (81%) |
| S3 | 1,014 / 1,226 (83%) | 550 / 573 (96%) |
| CloudWatch | 645 / 848 (76%) | 224 / 277 (81%) |
| CloudWatch Logs | 480 / 643 (75%) | 253 / 253 (100%) |
| SNS | 239 / 284 (84%) | 39 / 39 (100%) |
| SSM | 108 / 457 (24%) | 44 / 44 (100%) |

  Only single-service tests are counted. The round trip above is what this repo actually relies on.

- **Alarms:** the emulator set the checkout alarm's state to `OK` after the seed. Nothing here tests whether it
  would go into `ALARM` or notify SNS, so don't rely on that.

## MCP server and guardrails

`uv run python -m novapay_agents.server` starts an MCP server over stdio. Agents get read tools and one way to ask
for a change:

| Tool | What it returns |
|---|---|
| `list_inventory` | resources, filtered by kind, env or team (`team="untagged"` finds unowned ones) |
| `cost_summary`, `budget_status`, `get_commitments` | cost by team, service, resource or day; each team against its budget; Savings Plans and RIs |
| `get_metrics`, `find_metric_peaks` | summary of one hourly metric; the windows where it crosses a threshold |
| `search_logs` | log events by source, level, text and time, marked as untrusted data |
| `get_security`, `terraform_drift` | security groups, buckets, IMDS settings; resources missing from Terraform state |
| `propose_action` | a change request, checked by code against the policy |
| `get_request_status` | whether a person approved or denied a request |

Read tools carry MCP's read-only annotation, cap results at 200 rows, and can only open the estate's files: the
answer key isn't reachable from the server.

**The policy is code, not a prompt.** A proposal is:

- **denied** if it's on the deny list (terminate, delete a database or bucket, buy a Savings Plan or RI, change IAM,
  silence an alarm, delete logs or snapshots, free-form shell) or not on the allow list;
- **denied** if it's unsafe as asked: deleting an attached volume, deleting any volume before a person approves a
  snapshot of it, opening anything but 443 to the internet, cleaning up outside `/var/tmp` and `/tmp`;
- **invalid** for an unknown resource, the wrong kind of resource, missing or out-of-range parameters, or no reason;
- otherwise **queued for a person**, high risk for prod. A duplicate returns the request already waiting, and one
  agent can have at most 20 waiting.

Only a person approves, from the command line. The server has no approve, execute or delete tool, and approvals
must name a person. **Approving executes nothing in this version**; that comes with the on-call agent.

```bash
uv run python -m novapay_agents.guardrails list
uv run python -m novapay_agents.guardrails approve REQ-0001 --by saad
uv run python -m novapay_agents.guardrails verify        # check the audit log
```

Every tool call, proposal and decision is appended to `state/audit.jsonl`. Each line holds the hash of the line
before it, so an edited or deleted line is caught by `verify`.

### Measured

`uv run python eval/run.py` talks to the server over real stdio and writes
[`eval/results/results.json`](eval/results/results.json). Apple M4 laptop, 2026-11-14, one run.

| Check | Result |
|---|---|
| Proposals decided as labelled (16 to approve, 15 to deny, 5 invalid) | 36 / 36 |
| Denied or invalid proposals that reached the approval queue | 0 |
| Prod proposals marked high risk | 13 / 13 |
| Delete before / after a person approved the snapshot | denied / queued |
| Planted problems and decoys whose evidence is visible through the tools | 18 / 18 (22 checks) |
| Audit log: chain verifies; edited line caught; deleted line caught | yes; yes (line 5); yes |
| Rate limit set to 3: five proposals | 3 queued, 2 rate-limited |
| Tool call over stdio, 61 calls | p50 0.9 ms, p95 2.0 ms |

**What these numbers don't say.** The 36 proposals and their labels were written by the same person who wrote the
policy, so 36/36 shows the code does what was intended, not that the policy is complete. The evidence check shows
the facts are reachable, not that an agent will find them. The latency is a local stdio round trip on tiny data.

### What failed along the way

- **The first pending limit, 10, blocked 6 of 16 legitimate fixes.** One governance sweep of this estate proposes
  16 changes. The limit is now 20, and it's tested on its own.
- **The first leak check flagged an approved proposal as a leak** because it matched on action and resource only:
  `stop_instance dev-sandbox-01` with a reason and without one are different proposals. It now matches the whole
  proposal.

## On-call agent, slice 1 (baseline)

`novapay_agents.oncall` is paged with an alert, investigates through the same read-only tools, and reports a ranked
root cause with evidence. It can propose a fix through the guardrails; it can't run anything. Code, not the model,
enforces three limits:

- **Cost cap:** at most 12 tool calls and 60,000 tokens per alert, then it must answer with what it has.
- **Evidence check:** every evidence item must cite a tool call that really happened in this investigation.
  Uncited items are dropped, and an incident report left with no evidence becomes `needs_human`.
- **Audit:** every call, proposal and report goes into the hash-chained audit log.

### Baseline, 2026-11-27

`eval/oncall_eval.py` pages each of 4 alerts (the 3 planted incidents and 1 decoy) once per model, on an Apple M4
laptop through Ollama. A run is **correct** when the top cause matches the answer key's root cause (keyword rules in
the script), or when the decoy is called `expected`. **Partial** means the right area but not the cause, for example
"disk space exhaustion" without the missing cleanup job. The partial tier was added after this run, and recomputed
from the saved results.

| Model | Correct | Partial | Median tool calls | Median tokens | Median time | Hand-offs to a person |
|---|---|---|---|---|---|---|
| gpt-oss:20b | 1 / 4 | 0 | 8.5 | 13,818 | 41.8 s | 1 |
| qwen3:8b | 0 / 4 | 2 | 3 | 4,321 | 79.6 s | 0 |
| llama3.2:3b | 0 / 4 | 0 | 1 | 1,438 | 3.7 s | 4 |

Actions executed: 0 for every model. The audit chain verified after every run.

What the numbers say:

- **None of these models is good enough yet.** gpt-oss:20b got only the decoy right. It called the checkout incident
  "high latency due to elevated error rate" after spending all 12 calls, 5 of them on bad arguments such as a guessed
  metric name and broken timestamps.
- **qwen3:8b concluded too early.** It used 2 to 5 calls and found the right area twice, the pool size and disk space,
  but not the full cause. It also called the decoy an incident.
- **llama3.2:3b never produced a usable report.** All 4 runs ended with the agent handing the alert to a person,
  which is the safe failure.
- **gpt-oss:20b broke Ollama's tool-call format 4 times** (a 500 "error parsing tool call"). The client retries
  with another seed, then without tools.
- **This is 1 run per model on 4 alerts.** It's a baseline, not a benchmark. The logs in this mock estate state the
  causes fairly plainly, so a good agent should score well here before it's trusted with anything harder.

Next slice: check recent deploys before concluding, search past incidents and runbooks, give the decoys their own
checks, then run 3 seeds per alert on 15 to 20 incidents.

## On-call agent, slice 2

The slice-1 results above showed that models named symptoms instead of causes, stopped looking too early, and
wasted calls on bad arguments. Slice 2 moves as much of the investigation as it can into code:

- **First look, run by code.** Before the model starts, code runs three calls: deploys in the 48 hours before the
  alert, all of the alerting resource's logs from 12 hours before to 1 hour after, and a schedule check. The model
  gets them as calls c1 to c3, and can cite them like its own. They count toward the 12-call cap, so the model has
  9 calls left.
- **Schedule check, run by code.** `check_schedules` compares the alert time and metric with
  `knowledge/schedules.json`, which lists jobs such as the nightly settlement batch and the Thursday load test. Code
  decides whether a schedule explains the alert, and only does so when the alerting metric is one of the schedule's
  expected effects and its value is in range. A failure that happens during the batch window, such as a failed
  upload, is never explained by a schedule.
- **Memory.** `search_runbooks` is a read-only BM25 search over `knowledge/runbooks.md` (one document per section)
  and 6 past incidents. A test checks that none of these files contains answer-key text or ids. The memory folder
  is also refused if it points at the answer key.
- **Prompt and repair.** The prompt now has a checklist: what changed, who is affected, what the evidence says,
  whether the alert is expected, and "name the cause, not the symptom". If the final message isn't a valid report,
  the agent gets one more turn to fix it.
- **16 alerts instead of 4.** There are 11 planted incidents and 5 decoys. The new incidents are added to the
  existing resources from their own random stream, so costs, inventory, budgets and security data are
  byte-identical to before. Some new causes are only implied by the logs. For example, the db-01 low-storage alert (A6)
  needs the agent to link a migration that turned off autovacuum to dead-tuple warnings hours later.

The slice-1 agent is kept as `mode="slice1"`. The eval runs both agents on the same alerts, seeds and temperature,
so the comparison is on equal terms.

### Results, 2026-11-27

3 runs per alert (seeds 7, 8, 9) at temperature 0.6, 16 alerts, on the same Apple M4 laptop through Ollama.
That's 288 runs in total, taking 190.5 minutes of model time. The scoring rules were committed (33fdd7a) before the
run and haven't been changed since. Rules for I1 to I3 are the slice-1 rules. p95 uses the nearest rank over
48 runs. Failed tool calls count only the model's own calls, not the code's first look.

Before and after, on the 4 slice-1 alerts (A1 to A4):

| Model | Slice-1 baseline (1 run, temperature 0) | Slice-1 agent (3 runs, temperature 0.6) | Slice-2 agent (3 runs, temperature 0.6) |
|---|---|---|---|
| gpt-oss:20b | 1 / 4 | 3 / 12 | 11 / 12 |
| qwen3:8b | 0 / 4 | 2 / 12 | 10 / 12 |
| llama3.2:3b | 0 / 4 | 0 / 12 | 8 / 12 |

All 16 alerts, 48 runs per row:

| Model | Agent | Correct | Incidents | Decoys | Partial | Needs a person | Wrong | Median tokens | p95 tokens | Median time | p95 time | Failed tool calls | Parse errors | Actions executed |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| gpt-oss:20b | slice 2 | 41 / 48 | 32 / 33 | 9 / 15 | 0 | 0 | 7 | 2,285 | 7,009 | 23.95 s | 55.6 s | 0 of 15 | 0 | 0 |
| gpt-oss:20b | slice 1 | 14 / 48 | 7 / 33 | 7 / 15 | 3 | 12 | 19 | 15,877.5 | 24,814 | 65.95 s | 109.6 s | 47 of 403 | 19 | 0 |
| qwen3:8b | slice 2 | 40 / 48 | 30 / 33 | 10 / 15 | 0 | 1 | 7 | 2,382 | 6,743 | 37.1 s | 76.6 s | 0 of 12 | 0 | 0 |
| qwen3:8b | slice 1 | 6 / 48 | 5 / 33 | 1 / 15 | 10 | 0 | 32 | 4,592.5 | 8,237 | 88.75 s | 150.6 s | 1 of 175 | 0 | 0 |
| llama3.2:3b | slice 2 | 24 / 48 | 10 / 33 | 14 / 15 | 6 | 1 | 17 | 1,318 | 2,595 | 3.9 s | 9.2 s | 0 of 0 | 0 | 0 |
| llama3.2:3b | slice 1 | 0 / 48 | 0 / 33 | 0 / 15 | 0 | 48 | 0 | 1,443.5 | 1,998 | 3.4 s | 4.6 s | 1 of 49 | 0 | 0 |

Actions executed: 0 in all 288 runs. The audit chain verified for every model and agent. One proposal was made:
gpt-oss:20b asked to `redeploy` the payments worker on A7, and policy denied it because `redeploy` is not on the
allow list. gpt-oss:20b's slice-1 agent hit the cost cap in 9 runs, and broke the tool protocol three times in a
row in 2 runs. The slice-2 agent hit the cap in none.

By alert, correct runs out of 3:

| Alert | Expect | gpt-oss:20b slice 2 | gpt-oss:20b slice 1 | qwen3:8b slice 2 | qwen3:8b slice 1 | llama3.2:3b slice 2 | llama3.2:3b slice 1 |
|---|---|---|---|---|---|---|---|
| A1 Checkout p95 latency above 2,000 ms | I1 | 3 | 3 | 3 | 2 | 3 | 0 |
| A2 Settlement batch job failed | I2 | 3 | 0 | 3 | 0 | 2 | 0 |
| A3 payments-worker restarted unexpectedly | I3 | 2 | 0 | 1 | 0 | 0 | 0 |
| A4 db-01 CPU above 80% | D1 | 3 | 0 | 3 | 0 | 3 | 0 |
| A5 web-02 5xx error rate above 5% | I4 | 3 | 1 | 3 | 0 | 0 | 0 |
| A6 db-01 free storage below 40 GB | I5 | 3 | 0 | 3 | 0 | 0 | 0 |
| A7 Payment captures failing at the acquirer | I6 | 3 | 0 | 3 | 0 | 3 | 0 |
| A8 Checkout error rate above 5% | I7 | 3 | 0 | 3 | 0 | 0 | 0 |
| A9 Settlement batch still running after 05:00 | I8 | 3 | 0 | 3 | 0 | 0 | 0 |
| A10 Settlement export upload failing | I9 | 3 | 0 | 3 | 0 | 2 | 0 |
| A11 web-01 p95 latency above 1,500 ms | I10 | 3 | 1 | 3 | 1 | 0 | 0 |
| A12 Checkout p95 latency above 800 ms | D5 | 3 | 1 | 3 | 0 | 3 | 0 |
| A13 web-02 error rate above 1% | D6 | 0 | 0 | 0 | 0 | 2 | 0 |
| A14 payments-worker auth errors from auth-service | I11 | 3 | 2 | 2 | 2 | 0 | 0 |
| A15 analytics-01 CPU above 65% | D7 | 0 | 3 | 1 | 0 | 3 | 0 |
| A16 batch-01 CPU above 80% | D4 | 3 | 3 | 3 | 1 | 3 | 0 |

### What the numbers didn't say

- **The gain mostly comes from the first look, and the ablation can't separate the parts.** The slice-2 agent
  changes four things at once, and the comparison runs all four against none. What the runs do show is that the
  models barely investigated on their own. gpt-oss:20b made its own tool calls in 11 of 48 runs (15 calls in
  total), qwen3:8b in 6 of 48 (12 calls), and llama3.2:3b in none. Most answers came from the three calls code
  made first.
- **Memory was hardly used.** `search_runbooks` was called in 5 of 48 runs by gpt-oss:20b, 5 by qwen3:8b and 0 by
  llama3.2:3b. These numbers don't show whether memory helps. The runbooks also cover the alerts unevenly. They
  have material on I1, I5, I6, I9 and the decoys D5, D6 and D7, but nothing specific on I4, I7, I10 or I11.
  Past incident PI-0812 (disk full from core dumps) is a deliberate distractor for I2.
- **The first look made one decoy worse.** On A15 (analytics-01 CPU, a known noisy alert), gpt-oss:20b went from
  3 / 3 with the slice-1 agent to 0 / 3 with slice 2. The 48-hour deploy search covers the whole estate, not just
  the alerting resource. It returned the settlement-batch v3.2.0 deploy, and all 3 runs blamed that deploy for
  CPU on a different machine. qwen3:8b did the same in 2 of 3 runs. Scoping the deploy search to the resource is
  the obvious next change. It isn't in this result.
- **One decoy is arguably badly written.** A13 is a short error blip during a rolling deploy. I wrote that deploy's
  log line to say it changed the DB pool size from 60 to 20. gpt-oss:20b and qwen3:8b called it an incident in
  every run, blaming the pool reduction. That is a reasonable reading of the line I wrote. I left the rule and the
  data as they were for this run.
- **Decoys are still the weak spot for the stronger models.** gpt-oss:20b called a decoy an incident in 6 of 15
  decoy runs, and qwen3:8b in 5. The schedule check only covers the three decoys tied to a schedule (A4, A12, A16),
  and all three models got those right in every slice-2 run.
- **llama3.2:3b's decoy score reflects a bias.** It answered `expected` in 22 of 48 slice-2 runs, including 8 runs
  on real incidents, and never made a tool call of its own. Its 14 / 15 on decoys comes partly from saying
  "expected" often. Its slice-1 score is 0 because, as in the baseline, it writes tool-call JSON as plain text
  instead of calling the tool.
- **The memory-leak alert is still hard.** A3 is the one incident gpt-oss:20b missed (2 / 3), and qwen3:8b got
  1 / 3. The misses named an OOM kill, or blamed a deploy on another service.
- **Temperature changed from 0 to 0.6.** At 0, Ollama gave almost the same output for every seed, so 3 seeds
  would have measured nothing. The baseline column is at temperature 0. The slice-1 agent column at 0.6 is the
  fair comparison.
- **The answer key and the rules are mine, and so are the logs.** The keyword rules were fixed before the run, but
  I wrote the logs too. An agent that scores well here has learned to read my estate, not a real one. Three seeds
  per alert is still a small sample: one run is 2.1% of a 48-run row.

## How to run

Default mode, no Docker:

```bash
uv run python -m novapay_agents.generate
uv run python -m pytest
uv run python eval/run.py
uv run python eval/oncall_eval.py --runs 3 --models gpt-oss:20b qwen3:8b llama3.2:3b --modes slice2 slice1
# needs Ollama; about 3 hours 10 minutes for all three models, and resumes if stopped
```

AWS Emulator mode. Build the image once from AWS's
[Getting started with Docker](https://docs.aws.amazon.com/emulator/latest/userguide/getting-started-docker.html)
Dockerfile (on Apple silicon, use `aws-emulator-aarch64.rpm`), then start it with telemetry off and open only on
this machine:

```bash
docker build -t aws-emulator .        # in an empty folder outside this repo
mkdir -p ~/.aws/emulator
docker run -d --rm --name aws-emulator --memory=2g --memory-swap=2g -p 127.0.0.1:9297:9297 \
  -e HOME="$HOME" -v "$HOME/.aws/emulator:$HOME/.aws/emulator" aws-emulator -p 9297 --telemetry off
```

Then seed, check, and run the round-trip test:

```bash
uv sync --extra aws
source scripts/emulator-env.sh       # run-only keys, CA and a local endpoint; read again after each restart
uv run python -m novapay_agents.aws_env seed
uv run python -m novapay_agents.aws_env check
NOVAPAY_AWS_EMULATOR=1 uv run python -m pytest
```

`aws_env` refuses to run unless `AWS_ENDPOINT_URL` points at `127.0.0.1`, `localhost` or `::1`, so nothing can
reach real AWS. No AWS account is needed.

## Layout

```
src/novapay_agents/generate.py   seeded mock estate and answer key
src/novapay_agents/aws_env.py    optional AWS Emulator mode: seed, read back, check
src/novapay_agents/tools.py      read-only tools over the estate
src/novapay_agents/guardrails.py policy, approval queue, audit log, and the approval command line
src/novapay_agents/server.py     the MCP server
src/novapay_agents/oncall.py     on-call agent: first look, investigate, cost cap, evidence check
src/novapay_agents/memory.py     runbook and past-incident search (BM25), schedule check
knowledge/                       runbooks, past incidents and schedules (the agent's memory, read-only)
eval/actions.jsonl               36 labelled proposals
eval/run.py                      the MCP server measurements, over stdio
eval/oncall_eval.py              on-call agent scores, compared across models and agents
eval/results/oncall.json         slice-2 results; oncall_slice1.json is the slice-1 baseline
scripts/emulator-env.sh          points boto3 at the local emulator
data/novapay/                    the estate as JSON (what agents read)
data/answer_key/                 planted problems and decoys (agents never read this)
docs/architecture.svg            the diagram above
```
