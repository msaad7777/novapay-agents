# NovaPay runbooks

Written by the on-call rota. Generic guidance: confirm every step in today's data.

## Checkout web tier (web-01, web-02): latency or errors

- Check what changed first: deploys, canaries and config pushes in the last 48 hours (logs with source `deploy`).
  A change can target one instance only.
- Compare web-01 with web-02. If only one instance is affected, look for a change that reached only that
  instance. If both are affected, look at shared dependencies: db-01, the network, DNS.
- Read the error text in the instance logs. Timeouts waiting for a DB connection point at db-01 connections;
  name lookup failures point at DNS.
- Check db-01 `connections` against `max_connections`. Each web instance opens its own pool, so the total is
  pool size times instances.
- Fixes go through propose_action: rollback, flag off, config revert.

## Rolling deploys

- checkout-web rolls one instance at a time: drained, restarted, back in service.
- An error rate up to 2% on the drained instance for up to 15 minutes is expected while it drains. Errors on
  both instances, or past 15 minutes, are not.

## Core database (db-01)

- CPU 80-90% from 01:00 to 04:00 UTC is the nightly settlement batch (see the schedules check).
- Connections at `max_connections` means clients are queuing; find which client grew its pool.
- Free storage falling: look for tables growing in the db-01 logs (`pg_stat` lines), then for migrations or
  maintenance changes in the deploy log that could stop space being reclaimed.

## Settlement batch (batch-01)

- Runs nightly from 01:00 UTC and usually finishes about 03:30.
- Disk full: find what fills the disk; the batch writes working files under /var/tmp.
- Running late: compare with recent settlement-batch releases and with db-01 load.
- Upload failures to S3: read the error code. 403 AccessDenied usually means a policy or permission change
  rather than a network fault.

## Network paths

- batch-01 reaches S3 through nat-01. There is no S3 gateway VPC endpoint in the VPC yet.
- web-01 and web-02 resolve internal names (`*.internal`) through the VPC resolver set by the DHCP options.

## Payments worker (payments-worker-01)

- Restarts: check for OOM kills in the logs and the `mem_pct` trend. Restarts at a regular interval with memory
  climbing between them point at a leak; capture a heap profile and file a bug.
- The worker reads the acquirer API credential once, at start-up.
- Sunday 06:00 UTC is the patch window; a reboot then is planned.

## Analytics (analytics-01)

- Normal CPU is 45-70% through the day. The 65% CPU alert is known to be noisy (see past incidents).

## Load tests

- platform runs a k6 load test on checkout every Thursday 15:00-16:00 UTC. Latency up to about 1.2 s and higher
  CPU are expected; the error rate should stay under 0.5%.
