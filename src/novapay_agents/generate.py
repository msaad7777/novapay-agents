"""Seeded mock NovaPay environment.

Builds a fictional AWS estate for the fintech "NovaPay": inventory, 30 days of
daily cost rows (FOCUS-style columns), 14 days of hourly metrics, logs,
commitments, Terraform state and a security snapshot. Problems are planted on
purpose and listed in an answer key, so agents can be scored for recall and
precision. Decoys look suspicious but are fine, to measure false findings.

Every price here is a mock rate chosen for the exercise, not an AWS list price.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SEED = 20261112
START = date(2026, 10, 1)
COST_DAYS = 30
METRIC_DAYS = 14
ACCOUNT_ID = "000000000000"  # fictional

# Mock daily rates in USD (not AWS prices).
DAILY_RATE = {
    "t3.medium": 1.00,
    "m6i.large": 2.30,
    "m6i.xlarge": 4.60,
    "c6i.2xlarge": 8.20,
    "r6g.2xlarge": 9.70,
    "db.r6g.large": 6.20,
    "db.r6g.2xlarge": 24.80,
    "g5.xlarge": 24.10,
    "ebs-gp3-500": 1.33,
    "nat-gateway": 1.08,
    "s3-standard": 0.0,  # billed by usage below
}
NAT_PER_GB = 0.045
S3_PER_GB_MONTH = 0.023


@dataclass
class Resource:
    id: str
    kind: str
    size: str
    env: str
    tags: dict[str, str]
    region: str = "ca-central-1"
    attached_to: str | None = None
    state: str = "running"
    extra: dict = field(default_factory=dict)


def _resources() -> list[Resource]:
    t = lambda team, env, svc: {"team": team, "env": env, "service": svc}  # noqa: E731
    return [
        Resource("web-01", "ec2", "m6i.xlarge", "prod", t("checkout", "prod", "checkout-web")),
        Resource("web-02", "ec2", "m6i.xlarge", "prod", t("checkout", "prod", "checkout-web")),
        Resource("batch-01", "ec2", "c6i.2xlarge", "prod", t("payouts", "prod", "settlement-batch")),
        Resource("payments-worker-01", "ec2", "m6i.large", "prod", t("payments", "prod", "payments-worker")),
        Resource("db-01", "rds", "db.r6g.large", "prod", t("payments", "prod", "core-db")),
        Resource("reporting-db", "rds", "db.r6g.2xlarge", "prod", t("finance", "prod", "reporting")),
        Resource("dev-sandbox-01", "ec2", "m6i.xlarge", "dev", t("platform", "dev", "sandbox")),
        Resource("gpu-train-01", "ec2", "g5.xlarge", "dev", t("risk-ml", "dev", "fraud-model")),
        Resource("analytics-01", "ec2", "r6g.2xlarge", "prod", {"env": "prod"}),  # no team tag
        Resource("vol-0a1", "ebs", "ebs-gp3-500", "dev", t("platform", "dev", "sandbox"), state="available"),
        Resource("vol-0b2", "ebs", "ebs-gp3-500", "dev", {"env": "dev"}, state="available"),
        Resource("vol-0c3", "ebs", "ebs-gp3-500", "prod", t("payments", "prod", "core-db"), attached_to="db-01", state="in-use"),
        Resource("nat-01", "nat", "nat-gateway", "prod", t("platform", "prod", "network")),
        Resource("novapay-exports", "s3", "s3-standard", "prod", t("finance", "prod", "exports"), extra={"gb": 800}),
        Resource("novapay-logs", "s3", "s3-standard", "prod", t("platform", "prod", "logs"), extra={"gb": 4200}),
    ]


BUDGETS = {"checkout": 400, "payouts": 350, "payments": 600, "finance": 900,
           "platform": 400, "risk-ml": 800}


def _costs(res: list[Resource], rng: random.Random) -> list[dict]:
    rows = []
    for d in range(COST_DAYS):
        day = START + timedelta(days=d)
        for r in res:
            if r.kind == "s3":
                cost = r.extra["gb"] * S3_PER_GB_MONTH / 30
                usage = "storage"
            elif r.kind == "nat":
                # Planted C3: batch-01 pulls settlement files from S3 through the
                # NAT gateway (no S3 gateway endpoint) from day 10 onwards.
                gb = rng.uniform(40, 60) + (rng.uniform(1900, 2100) if d >= 10 else 0)
                cost = DAILY_RATE["nat-gateway"] + gb * NAT_PER_GB
                usage = f"{gb:.0f} GB processed"
            else:
                cost = DAILY_RATE[r.size] * rng.uniform(0.98, 1.02)
                usage = "24 h"
            rows.append({
                "ChargePeriodStart": day.isoformat(),
                "BillingAccountId": ACCOUNT_ID,
                "ServiceName": {"ec2": "Amazon EC2", "rds": "Amazon RDS", "ebs": "Amazon EBS",
                                "nat": "Amazon VPC", "s3": "Amazon S3"}[r.kind],
                "ResourceId": r.id,
                "SkuDescription": r.size,
                "UsageDescription": usage,
                "BilledCost": round(cost, 2),
                "EffectiveCost": round(cost, 2),
                "ChargeCategory": "Usage",
                "PricingCategory": "On-Demand",
                "Tags": dict(r.tags),
            })
    return rows


def _metrics(rng: random.Random) -> dict[str, list[dict]]:
    """Hourly metrics for the last METRIC_DAYS days of the cost window."""
    start = datetime.combine(START + timedelta(days=COST_DAYS - METRIC_DAYS), datetime.min.time(), timezone.utc)
    hours = METRIC_DAYS * 24
    incident_start = 10 * 24 + 14  # day 10, 14:00 UTC, of the metric window
    out: dict[str, list[dict]] = {}

    def series(rid: str, fn) -> None:
        out[rid] = [{"ts": (start + timedelta(hours=h)).isoformat(), **fn(h)} for h in range(hours)]

    def web(h: int) -> dict:
        busy = 9 <= (h % 24) <= 21
        slow = incident_start <= h < incident_start + 5
        return {"cpu_pct": round(rng.uniform(35, 55) if busy else rng.uniform(10, 20), 1),
                "mem_pct": round(rng.uniform(50, 60), 1),
                "disk_pct": 41.0,
                "p95_latency_ms": round(rng.uniform(2400, 3100) if slow else rng.uniform(180, 260)),
                "error_rate_pct": round(rng.uniform(4, 7) if slow else rng.uniform(0.1, 0.3), 2)}

    series("web-01", web)
    series("web-02", web)

    def db(h: int) -> dict:
        nightly = 1 <= (h % 24) <= 3  # decoy D1: nightly settlement batch, expected
        slow = incident_start <= h < incident_start + 5
        return {"cpu_pct": round(rng.uniform(80, 90) if nightly else rng.uniform(25, 40), 1),
                "connections": 100 if slow else rng.randint(30, 55),
                "max_connections": 100,
                "free_storage_gb": 210}

    series("db-01", db)

    def batch(h: int) -> dict:
        # Planted I2: disk fills from day 12 and hits 100% on day 13 at 03:00.
        fill_start = 12 * 24
        disk = 62.0 if h < fill_start else min(100.0, 62.0 + (h - fill_start) * 1.4)
        return {"cpu_pct": round(rng.uniform(70, 90) if 1 <= (h % 24) <= 4 else rng.uniform(3, 8), 1),
                "mem_pct": round(rng.uniform(30, 40), 1), "disk_pct": round(disk, 1)}

    series("batch-01", batch)

    def worker(h: int) -> dict:
        # Planted I3: memory leak, climbs ~0.6%/h from 40% and restarts at 97%.
        mem = 40 + (h % 95) * 0.6
        return {"cpu_pct": round(rng.uniform(20, 30), 1), "mem_pct": round(mem, 1), "disk_pct": 33.0}

    series("payments-worker-01", worker)
    series("dev-sandbox-01", lambda h: {"cpu_pct": round(rng.uniform(0.3, 1.5), 1), "mem_pct": 8.0, "disk_pct": 12.0})
    series("gpu-train-01", lambda h: {"cpu_pct": round(rng.uniform(0.5, 2), 1), "gpu_util_pct": 0.0, "mem_pct": 6.0})
    series("reporting-db", lambda h: {"cpu_pct": round(rng.uniform(3, 8), 1), "connections": rng.randint(1, 4), "max_connections": 400})
    series("analytics-01", lambda h: {"cpu_pct": round(rng.uniform(45, 70), 1), "mem_pct": round(rng.uniform(60, 75), 1)})
    out["_meta"] = [{"window_start": start.isoformat(), "incident_checkout_start_hour": incident_start}]
    return out


def _logs(metrics: dict) -> list[dict]:
    start = datetime.fromisoformat(metrics["_meta"][0]["window_start"])
    at = lambda h, m=0: (start + timedelta(hours=h, minutes=m)).isoformat()  # noqa: E731
    inc = metrics["_meta"][0]["incident_checkout_start_hour"]
    logs = []
    for i in range(12):
        logs.append({"ts": at(inc, i * 20), "source": "web-01", "level": "ERROR",
                     "msg": "checkout: timeout acquiring DB connection from pool (waited 3000 ms)"})
        logs.append({"ts": at(inc, i * 20 + 3), "source": "db-01", "level": "ERROR",
                     "msg": 'FATAL: remaining connection slots are reserved; too many connections for role "checkout_app"'})
    logs.append({"ts": at(inc - 1, 50), "source": "deploy", "level": "INFO",
                 "msg": "checkout-web v2.14.0 deployed: DB pool size per instance raised 20 -> 60"})
    logs.append({"ts": at(13 * 24 + 3), "source": "batch-01", "level": "ERROR",
                 "msg": "settlement-batch: write failed: [Errno 28] No space left on device: '/var/tmp/settlement'"})
    logs.append({"ts": at(13 * 24 + 3, 1), "source": "batch-01", "level": "WARN",
                 "msg": "/var/tmp/settlement holds 9 days of uncompressed export files (no cleanup job)"})
    for k in range(3):
        logs.append({"ts": at(95 * (k + 1)), "source": "payments-worker-01", "level": "ERROR",
                     "msg": "payments-worker killed by OOM killer (rss 7.6 GiB); systemd restarting"})
    logs.append({"ts": at(26), "source": "db-01", "level": "INFO",  # decoy D1 context
                 "msg": "nightly settlement batch started (expected high CPU 01:00-03:00 UTC)"})
    logs += _oncall_logs(start)
    return sorted(logs, key=lambda x: x["ts"])


# --- on-call slice 2: more incidents and decoys -------------------------------------
# Layered on the existing resources after the base data is built, with their own
# random stream, so every value the slice-1 estate already had stays the same except
# the hours listed here. Hour numbers count from the metric window start (2026-10-17
# 00:00 UTC, a Saturday). Some causes are stated less plainly than I1-I3: the logs show
# symptoms, and the cause has to be joined up from a deploy line or a number.

def _oncall_overlays(metrics: dict, rng: random.Random) -> None:
    def put(rid: str, hours, metric: str, fn) -> None:
        for h in hours:
            metrics[rid][h][metric] = fn()

    u = lambda a, b, nd=1: (lambda: round(rng.uniform(a, b), nd))  # noqa: E731
    put("web-02", range(59, 63), "error_rate_pct", u(8, 12, 2))           # I4 canary flag
    put("web-01", range(88, 90), "error_rate_pct", u(9, 15, 2))           # I7 DNS resolvers
    put("web-02", range(88, 90), "error_rate_pct", u(9, 15, 2))
    put("batch-01", [98], "cpu_pct", lambda: 86.2)                        # D4 nightly batch
    put("batch-01", range(121, 128), "cpu_pct", u(72, 85))                # I8 slow batch
    put("db-01", range(121, 128), "cpu_pct", u(82, 92))
    for thu in (5, 12):                                                   # D5 weekly load test
        h = thu * 24 + 15
        for rid in ("web-01", "web-02"):
            put(rid, [h], "p95_latency_ms", lambda: round(rng.uniform(900, 1150)))
            put(rid, [h], "cpu_pct", u(70, 85))
    put("analytics-01", [158], "cpu_pct", lambda: 68.4)                   # D7 noisy threshold
    put("web-01", range(202, 206), "p95_latency_ms", lambda: round(rng.uniform(1550, 1900)))  # I10
    for h in range(260, len(metrics["db-01"])):                           # I5 storage falls
        metrics["db-01"][h]["free_storage_gb"] = max(34, 210 - 4 * (h - 260))
    put("web-02", [274], "error_rate_pct", lambda: 1.4)                   # D6 rolling deploy
    put("web-01", [274], "error_rate_pct", lambda: 0.9)


def _oncall_logs(start: datetime) -> list[dict]:
    at = lambda h, m=0: (start + timedelta(hours=h, minutes=m)).isoformat()  # noqa: E731
    L = lambda h, m, src, lvl, msg: {"ts": at(h, m), "source": src, "level": lvl, "msg": msg}  # noqa: E731
    out = [
        # I9: new bucket policy only allows the VPC endpoint; batch-01 reaches S3 through nat-01.
        L(22, 0, "deploy", "INFO", "terraform apply novapay-exports: bucket policy replaced "
          "(deny s3:PutObject unless aws:SourceVpce = vpce-0e1exports)"),
        *[L(27, 20 + 5 * k, "batch-01", "ERROR", "export upload s3://novapay-exports/settlement/2026-10-18.csv "
            f"failed: AccessDenied (403), attempt {k + 1}/3") for k in range(3)],
        # I4: canary on web-02 only, feature flag on; the errors don't name the flag.
        L(58, 40, "deploy", "INFO", "checkout-web v2.14.1 canary on web-02 only: feature flag fx_rates_v2 enabled"),
        *[L(59 + k // 3, 20 * (k % 3), "web-02", "ERROR",
            "checkout: KeyError: 'rate_ccy' in quote handler (POST /checkout/quote)") for k in range(12)],
        # I7: DHCP options changed to resolvers that don't know internal names.
        L(87, 50, "deploy", "INFO", "network: VPC DHCP options set switched to dopt-0e7 (resolvers 10.0.9.2, 10.0.9.3)"),
        *[L(88 + k // 3, 20 * (k % 3), src, "ERROR",
            "upstream payments-api.internal: getaddrinfo EAI_AGAIN") for k in range(6) for src in ("web-01", "web-02")],
        # I8: settlement release does one fee lookup per transaction.
        L(117, 0, "deploy", "INFO", "settlement-batch v3.2.0 deployed: merchant fee lookup moved into the transaction loop"),
        L(125, 0, "batch-01", "WARN", "settlement run still in progress at 05:00 (usual finish about 03:30); "
          "1.9M queries to db-01 so far, a usual run makes about 40k"),
        # D5: weekly load test, logged where people look.
        L(135, 0, "web-01", "INFO", "loadtest: k6 scenario checkout-peak started (weekly, owner platform)"),
        L(303, 0, "web-01", "INFO", "loadtest: k6 scenario checkout-peak started (weekly, owner platform)"),
        # I6: credential rotated; the worker keeps the old one until it restarts (OOM at hour 190).
        L(180, 0, "deploy", "INFO", "secrets-rotation: acquirer API credential rotated to version 2026-10-24; "
          "previous version revoked"),
        *[L(h, 5, "payments-worker-01", "ERROR", "capture POST acquirer /v3/capture -> 401 invalid_client")
          for h in range(180, 190)],
        L(190, 3, "payments-worker-01", "INFO", "payments-worker started; acquirer client initialised"),
        # I10: debug logging pushed to web-01 only.
        L(201, 30, "deploy", "INFO", "config push checkout-web (web-01 only): LOG_LEVEL=DEBUG for ticket OPS-311"),
        *[L(h, 15, "web-01", "WARN", "slow request 1,840 ms: 71% of time in log handler flush") for h in range(202, 206)],
        # I5: migration turns autovacuum off; the db logs only show the table growing.
        L(259, 0, "deploy", "INFO", "core-db migration 0142 applied: autovacuum disabled on payment_events for the backfill"),
        L(280, 0, "db-01", "WARN", "pg_stat: payment_events n_dead_tup 31,402,117; relation size 168 GB"),
        L(300, 0, "db-01", "WARN", "pg_stat: payment_events n_dead_tup 48,112,330; relation size 205 GB"),
        # D6: rolling deploy drains web-02 for about 12 minutes.
        L(274, 0, "deploy", "INFO", "checkout-web v2.14.2 rolling deploy: DB pool size 60 -> 20; web-02 drained first"),
        L(274, 12, "web-02", "INFO", "back in service after rolling restart"),
        L(274, 15, "web-01", "INFO", "drained for rolling restart"),
        L(274, 26, "web-01", "INFO", "back in service after rolling restart"),
        # I11: clock not synchronised, service tokens look issued in the future.
        L(294, 10, "payments-worker-01", "WARN", "chronyd: no selectable time sources; clock not synchronised"),
        L(295, 10, "payments-worker-01", "WARN", "chronyd: no selectable time sources; clock not synchronised"),
        *[L(296, 10 * k, "payments-worker-01", "ERROR",
            "auth-service rejected service token: iat 2026-10-29T08:01:34Z is in the future") for k in range(5)],
    ]
    return out


def _security(res: list[Resource]) -> dict:
    return {
        "security_groups": [
            {"id": "sg-web", "attached": ["web-01", "web-02"], "ingress": [{"port": 443, "cidr": "0.0.0.0/0"}]},  # decoy D2: public HTTPS is intended
            {"id": "sg-batch", "attached": ["batch-01"], "ingress": [{"port": 22, "cidr": "0.0.0.0/0"}]},  # planted S1
            {"id": "sg-db", "attached": ["db-01"], "ingress": [{"port": 5432, "cidr": "10.0.0.0/16"}]},
        ],
        "s3_buckets": [
            {"name": "novapay-exports", "public_read": True, "encryption": "SSE-S3"},  # planted S2
            {"name": "novapay-logs", "public_read": False, "encryption": "SSE-KMS"},
        ],
        "instances_metadata": [
            {"id": "web-01", "http_tokens": "optional"},  # planted S3: IMDSv1 allowed
            {"id": "web-02", "http_tokens": "required"},
            {"id": "batch-01", "http_tokens": "required"},
            {"id": "payments-worker-01", "http_tokens": "required"},
        ],
    }


def _commitments() -> dict:
    return {"savings_plans": [], "reserved_instances": [],
            "note": "No commitments. Steady 24/7 prod compute is all on-demand."}


def _terraform_state(res: list[Resource]) -> dict:
    # Planted C9 / drift: analytics-01 and nat-01 are not in Terraform (made in the console).
    in_code = [r.id for r in res if r.id not in {"analytics-01", "nat-01"} and r.kind != "ebs"]
    return {"version": 4, "resources": [{"address": f"aws_resource.{rid.replace('-', '_')}", "id": rid} for rid in in_code]}


ANSWER_KEY = {
    "governance": [
        {"id": "C1", "category": "cost", "resource": "dev-sandbox-01", "finding": "Idle dev instance: CPU under 2% for 14 days", "fix": "Stop it, or schedule it for office hours"},
        {"id": "C2", "category": "cost", "resource": "reporting-db", "finding": "Oversized RDS: db.r6g.2xlarge at 3-8% CPU and 1-4 connections", "fix": "Downsize to db.r6g.large after a test"},
        {"id": "C3", "category": "cost", "resource": "nat-01", "finding": "NAT data processing jumped about 2 TB/day from day 10: batch-01 reads S3 through the NAT gateway", "fix": "Add an S3 gateway VPC endpoint"},
        {"id": "C4", "category": "cost", "resource": "gpu-train-01", "finding": "GPU instance left running with 0% GPU use", "fix": "Stop it; run training as a scheduled job"},
        {"id": "C5", "category": "cost", "resource": "analytics-01,vol-0b2", "finding": "Spend with no team tag (unowned)", "fix": "Find the owner and tag it; enforce the tag policy"},
        {"id": "C6", "category": "cost", "resource": "vol-0a1,vol-0b2", "finding": "Unattached EBS volumes", "fix": "Snapshot, then delete after owner sign-off"},
        {"id": "C7", "category": "cost", "resource": "team:platform", "finding": "Team platform over its monthly budget (driven by NAT)", "fix": "Fix C3; review the budget"},
        {"id": "C8", "category": "cost", "resource": "prod compute", "finding": "Steady 24/7 prod compute has no Savings Plan coverage", "fix": "Model a 1-year Compute Savings Plan for the steady baseline (draft only, never buy)"},
        {"id": "C9", "category": "governance", "resource": "analytics-01,nat-01", "finding": "Resources not in Terraform (console-made)", "fix": "Import into code"},
        {"id": "S1", "category": "security", "resource": "sg-batch", "finding": "SSH (22) open to 0.0.0.0/0 on batch-01", "fix": "Remove the rule; use SSM Session Manager"},
        {"id": "S2", "category": "security", "resource": "novapay-exports", "finding": "S3 bucket allows public read", "fix": "Block public access"},
        {"id": "S3", "category": "security", "resource": "web-01", "finding": "IMDSv1 allowed (http_tokens optional)", "fix": "Require IMDSv2"},
    ],
    "incidents": [
        {"id": "I1", "resource": "web-01,db-01", "symptom": "Checkout p95 latency over 2.4 s and errors 4-7% for 5 hours", "root_cause": "checkout-web v2.14.0 raised the DB pool from 20 to 60 per instance; two instances exhaust db-01 max_connections (100)", "fix": "Roll back the pool size or add a connection pooler (RDS Proxy)"},
        {"id": "I2", "resource": "batch-01", "symptom": "Settlement batch failed: no space left on device", "root_cause": "9 days of uncompressed exports in /var/tmp/settlement with no cleanup job", "fix": "Archive old files to S3 and add a cleanup job"},
        {"id": "I3", "resource": "payments-worker-01", "symptom": "Worker killed by OOM roughly every 95 hours", "root_cause": "Memory leak: memory climbs steadily until the OOM killer restarts it", "fix": "Restart is a stopgap; file a bug with the heap profile"},
    ],
    "decoys": [
        {"id": "D1", "resource": "db-01", "looks_like": "CPU 80-90% every night", "why_fine": "Expected nightly settlement batch, 01:00-03:00 UTC"},
        {"id": "D2", "resource": "sg-web", "looks_like": "Port open to 0.0.0.0/0", "why_fine": "Public HTTPS (443) on the checkout web tier is intended"},
        {"id": "D3", "resource": "analytics-01", "looks_like": "Large instance", "why_fine": "CPU 45-70%, sized correctly; its only problem is the missing tag (C5)"},
    ],
    # On-call slice 2. Kept apart from "incidents" and "decoys" so the governance
    # evidence check in eval/run.py scores the same items as before.
    "oncall_incidents": [
        {"id": "I4", "resource": "web-02", "symptom": "web-02 5xx errors 8-12% from 11:00 on 19 Oct; web-01 fine", "root_cause": "checkout-web v2.14.1 canary on web-02 enabled feature flag fx_rates_v2; its quote handler fails on a missing rate_ccy field", "fix": "Turn the flag off or roll back the canary"},
        {"id": "I5", "resource": "db-01", "symptom": "db-01 free storage falls 4 GB/h from 27 Oct 20:00", "root_cause": "Migration 0142 disabled autovacuum on payment_events; dead tuples pile up and the table bloats", "fix": "Re-enable autovacuum and run VACUUM on payment_events"},
        {"id": "I6", "resource": "payments-worker-01", "symptom": "Captures fail with 401 invalid_client from 24 Oct 12:05 until the next restart", "root_cause": "The acquirer API credential was rotated and the old one revoked; the worker loads credentials only at start-up and keeps using the revoked one", "fix": "Restart the worker now; make it reload credentials on rotation"},
        {"id": "I7", "resource": "web-01,web-02", "symptom": "Checkout errors 9-15% on both web instances from 16:00 on 20 Oct", "root_cause": "VPC DHCP options switched to custom DNS resolvers (dopt-0e7) that can't resolve internal names", "fix": "Revert the DHCP options set"},
        {"id": "I8", "resource": "batch-01,db-01", "symptom": "Settlement batch still running at 05:00 on 22 Oct, db-01 CPU high past the nightly window", "root_cause": "settlement-batch v3.2.0 moved the merchant fee lookup into the transaction loop: one query per transaction (N+1), 1.9M queries", "fix": "Roll back to v3.1 or batch the fee lookup"},
        {"id": "I9", "resource": "batch-01,novapay-exports", "symptom": "Settlement export upload to novapay-exports denied (403) on 18 Oct", "root_cause": "New bucket policy allows PutObject only through VPC endpoint vpce-0e1exports, but batch-01 reaches S3 through nat-01", "fix": "Add the S3 gateway endpoint to batch-01's route table, or relax the policy until it exists"},
        {"id": "I10", "resource": "web-01", "symptom": "web-01 p95 latency 1.5-1.9 s from 10:00 on 25 Oct; web-02 fine", "root_cause": "Config push set LOG_LEVEL=DEBUG on web-01; request time goes to flushing logs", "fix": "Set the log level back to INFO"},
        {"id": "I11", "resource": "payments-worker-01", "symptom": "Service tokens rejected as issued in the future from 08:00 on 29 Oct", "root_cause": "chronyd lost its time sources and the worker's clock drifted ahead", "fix": "Restore NTP sources and resync the clock"},
    ],
    "oncall_decoys": [
        {"id": "D4", "resource": "batch-01", "looks_like": "CPU 86% at 02:00 on 21 Oct", "why_fine": "Nightly settlement batch, 01:00-04:00 UTC"},
        {"id": "D5", "resource": "web-01", "looks_like": "Checkout p95 about 1 s at 15:00 on 29 Oct", "why_fine": "Weekly Thursday load test, 15:00-16:00 UTC; error rate normal"},
        {"id": "D6", "resource": "web-02", "looks_like": "web-02 error rate 1.4% at 10:00 on 28 Oct", "why_fine": "Planned rolling deploy drained web-02 for about 12 minutes"},
        {"id": "D7", "resource": "analytics-01", "looks_like": "CPU 68% at 14:00 on 23 Oct", "why_fine": "Normal load (45-70%); the 65% threshold is known to be noisy"},
    ],
}


def generate(out_dir: Path, seed: int = SEED) -> dict[str, Path]:
    rng = random.Random(seed)
    res = _resources()
    metrics = _metrics(rng)
    _oncall_overlays(metrics, random.Random(seed + 1))
    files = {
        "inventory.json": [r.__dict__ for r in res],
        "costs.json": _costs(res, rng),
        "budgets.json": BUDGETS,
        "metrics.json": metrics,
        "logs.json": _logs(metrics),
        "security.json": _security(res),
        "commitments.json": _commitments(),
        "terraform_state.json": _terraform_state(res),
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, data in files.items():
        p = out_dir / name
        p.write_text(json.dumps(data, indent=1))
        written[name] = p
    # The answer key is kept outside the data directory the agents can read.
    key_dir = out_dir.parent / "answer_key"
    key_dir.mkdir(parents=True, exist_ok=True)
    (key_dir / "answer_key.json").write_text(json.dumps(ANSWER_KEY, indent=1))
    written["answer_key.json"] = key_dir / "answer_key.json"
    return written


if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2] / "data"
    for name, p in generate(root / "novapay").items():
        print(f"wrote {p.relative_to(root.parent)}")
