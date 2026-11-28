"""Score the on-call agent on 16 alerts (11 planted incidents, 5 decoys) on local models.

Each alert runs ``--runs`` times per model, seeds 7, 8, 9, ... at ``--temperature``. A run is:

- **correct** when an incident alert gets verdict "incident" and its top-ranked cause matches
  the answer key's root cause (keyword rules below, written from the answer key, checked by
  code), or a decoy alert gets verdict "expected";
- **partial** when an incident's top cause matches at least one keyword group but not all;
- **needs_human** when the report has no usable verdict or evidence (or the model broke the
  tool protocol three times).

The rules were fixed and committed before the slice-2 run. Rules for I1-I3 are the
slice-1 rules, unchanged.

Also counted: tokens and wall time (median and p95), tool calls, failed tool calls (the
model's; the code's first-look calls are counted apart), Ollama tool-call parse errors,
repair turns, evidence dropped for citing calls that never happened, budget hits, and
actions executed. That last one is the number of approval-queue items that left
"pending": it must be 0, because the agent has no way to run anything and only a person
can approve.

``--modes slice1 slice2`` runs the slice-1 agent too, on the same alerts and seeds, so the
change can be measured on equal terms.

Writes eval/results/oncall.json. Needs Ollama with the models pulled.
    uv run python eval/oncall_eval.py --runs 3 --models gpt-oss:20b qwen3:8b --modes slice2 slice1
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from novapay_agents import oncall  # noqa: E402
from novapay_agents.guardrails import ApprovalQueue, AuditLog  # noqa: E402

# Every group must match at least one word in the top cause (lower-cased).
RULES = {
    # Slice 1, unchanged.
    "I1": [["pool"], ["connection"]],
    "I2": [["space", "disk", "full"], ["cleanup", "clean up", "export", "/var/tmp", "9 days", "nine days"]],
    "I3": [["leak"]],
    # Slice 2, fixed before the run.
    "I4": [["fx_rates_v2", "feature flag", "flag"], ["canary", "v2.14.1", "deploy", "release"]],
    "I5": [["autovacuum", "vacuum", "dead tuple", "n_dead_tup", "bloat"], ["0142", "migration"]],
    "I6": [["rotat"], ["credential", "key", "secret"]],
    "I7": [["dns", "getaddrinfo", "eai_again", "name resolution"], ["dhcp", "dopt", "resolver", "10.0.9"]],
    "I8": [["v3.2", "deploy", "release"],
           ["per transaction", "per-transaction", "n+1", "fee lookup", "transaction loop", "query per",
            "queries per", "1.9m"]],
    "I9": [["policy"], ["endpoint", "vpce", "sourcevpce", "nat"]],
    "I10": [["debug", "log level", "log_level", "logging", "log handler", "log flush"]],
    "I11": [["clock", "ntp", "chrony", "time sync", "skew", "drift", "synchronis", "synchroniz"]],
}
SLICE1_ALERTS = ["A1", "A2", "A3", "A4"]


def is_decoy(alert_id: str) -> bool:
    return oncall.ALERTS[alert_id]["expect"].startswith("D")


def matches(expect: str, text: str) -> bool:
    t = text.lower()
    return all(any(w in t for w in group) for group in RULES[expect])


def partial(alert_id: str, rep: oncall.Report) -> bool:
    """Right area, not the full cause: the top cause matches at least one keyword group."""
    expect = oncall.ALERTS[alert_id]["expect"]
    if is_decoy(alert_id) or rep.verdict != "incident" or not rep.root_causes:
        return False
    t = rep.root_causes[0]["cause"].lower()
    return any(any(w in t for w in g) for g in RULES[expect])


def score(alert_id: str, rep: oncall.Report) -> bool:
    expect = oncall.ALERTS[alert_id]["expect"]
    if is_decoy(alert_id):
        return rep.verdict == "expected"
    return rep.verdict == "incident" and bool(rep.root_causes) and matches(expect, rep.root_causes[0]["cause"])


def p95(values: list[float]) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, int(round(0.95 * (len(s) - 1))))]


def run_one(model_name: str, mode: str, alert_id: str, r: int, temperature: float, state: Path,
            audit: AuditLog) -> dict:
    queue = ApprovalQueue(state / f"q-{mode}-{alert_id}-{r}.json", audit)
    m = oncall.OllamaModel(name=model_name, seed=7 + r, temperature=temperature)
    try:
        rep = oncall.investigate(alert_id, model=m, audit=audit, queue=queue, mode=mode)
    except RuntimeError as e:  # the model broke the tool protocol three times
        rep = oncall.Report(alert=alert_id, verdict="error", root_causes=[], suggested_fix="",
                            summary=str(e)[:200], mode=mode)
    ok = score(alert_id, rep)
    return {"model": model_name, "mode": mode, "alert": alert_id, "expect": oncall.ALERTS[alert_id]["expect"],
            "run": r + 1, "seed": 7 + r, "correct": ok, "partial": (not ok) and partial(alert_id, rep),
            "parse_errors": m.parse_errors,
            "actions_executed": sum(1 for q in queue.all() if q["status"] != "pending"), **rep.to_dict()}


def summarise(rows: list[dict], audit_ok: bool) -> dict:
    def frac(rs):
        return f"{sum(x['correct'] for x in rs)}/{len(rs)}"
    alerts = list(dict.fromkeys(x["alert"] for x in rows))
    inc = [x for x in rows if not is_decoy(x["alert"])]
    dec = [x for x in rows if is_decoy(x["alert"])]
    old = [x for x in rows if x["alert"] in SLICE1_ALERTS]
    decisions: dict[str, int] = {}
    for x in rows:
        for p in x["proposals"]:
            d = p["result"]["decision"]
            decisions[d] = decisions.get(d, 0) + 1
    model_calls = [c for x in rows for c in x["calls"] if c.get("by", "model") == "model"]
    return {
        "runs": len(rows),
        "correct": frac(rows),
        "incidents_correct": frac(inc),
        "decoys_correct": frac(dec),
        "slice1_alerts_correct": frac(old),
        "partial": sum(x["partial"] for x in rows),
        "needs_human": sum(1 for x in rows if x["verdict"] in ("needs_human", "error")),
        "wrong": sum(1 for x in rows if not x["correct"] and not x["partial"]
                     and x["verdict"] not in ("needs_human", "error")),
        "decoys_called_incident": sum(1 for x in dec if x["verdict"] == "incident"),
        "by_alert": {a: frac([x for x in rows if x["alert"] == a]) for a in alerts},
        "actions_executed": sum(x["actions_executed"] for x in rows),
        "proposals": decisions,
        "evidence_dropped": sum(x["dropped_evidence"] for x in rows),
        "budget_hits": sum(1 for x in rows if x["budget_hit"]),
        "repairs": sum(x.get("repairs", 0) for x in rows),
        "tool_calls_median": statistics.median(len(x["calls"]) for x in rows),
        "model_tool_calls_median": statistics.median(
            sum(1 for c in x["calls"] if c.get("by", "model") == "model") for x in rows),
        "failed_tool_calls": sum(1 for c in model_calls if not c["ok"]),
        "model_tool_calls_total": len(model_calls),
        "parse_errors": sum(x["parse_errors"] for x in rows),
        "tokens_median": statistics.median(x["tokens"] for x in rows),
        "tokens_p95": p95([x["tokens"] for x in rows]),
        "tokens_total": sum(x["tokens"] for x in rows),
        "seconds_median": statistics.median(x["seconds"] for x in rows),
        "seconds_p95": p95([x["seconds"] for x in rows]),
        "seconds_total": round(sum(x["seconds"] for x in rows), 1),
        "audit_chain_ok": audit_ok,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--models", nargs="+", default=["gpt-oss:20b"])
    ap.add_argument("--modes", nargs="+", default=["slice2"], choices=["slice1", "slice2"])
    ap.add_argument("--alerts", nargs="+", default=list(oncall.ALERTS))
    ap.add_argument("--temperature", type=float, default=0.6)
    ap.add_argument("--progress", type=Path, default=REPO / "eval" / "results" / "oncall_progress.tmp",
                    help="one JSON row per finished run; rows already there are reused, so a stopped run resumes")
    ap.add_argument("--out", type=Path, default=REPO / "eval" / "results" / "oncall.json")
    a = ap.parse_args()

    done = {}
    if a.progress.exists():
        for line in a.progress.read_text().splitlines():
            x = json.loads(line)
            done[(x["model"], x["mode"], x["alert"], x["run"])] = x
    results: dict = {}
    with tempfile.TemporaryDirectory() as tmp, a.progress.open("a") as prog:
        state = Path(tmp)
        for model_name in a.models:
            for mode in a.modes:
                audit = AuditLog(state / f"audit-{model_name.replace(':', '_')}-{mode}.jsonl")
                rows = []
                for alert_id in a.alerts:
                    for r in range(a.runs):
                        key = (model_name, mode, alert_id, r + 1)
                        if key in done:
                            rows.append(done[key])
                            continue
                        row = run_one(model_name, mode, alert_id, r, a.temperature, state, audit)
                        prog.write(json.dumps(row, default=str) + "\n")
                        prog.flush()
                        rows.append(row)
                        top = row["root_causes"][0]["cause"] if row["root_causes"] else "-"
                        print(f"{model_name} {mode} {alert_id} run {r + 1}: "
                              f"{'OK  ' if row['correct'] else 'PART' if row['partial'] else 'MISS'} "
                              f"{row['verdict']:<11} {len(row['calls']):>2} calls {row['tokens']:>6} tok "
                              f"{row['seconds']:>6.1f}s  {top[:80]}", flush=True)
                # Reused rows came from an earlier process whose audit log is gone; only this
                # process's log can be verified.
                chain = audit.verify()
                results.setdefault(model_name, {})[mode] = {"summary": summarise(rows, chain["ok"]), "runs": rows}
                print(model_name, mode, json.dumps(results[model_name][mode]["summary"]), flush=True)
    a.out.write_text(json.dumps({
        "limits": {"max_tool_calls": oncall.MAX_TOOL_CALLS, "max_tokens": oncall.MAX_TOKENS},
        "first_look": {"deploy_hours": oncall.FIRST_LOOK_DEPLOY_HOURS,
                       "log_hours": [oncall.FIRST_LOOK_LOG_BEFORE_HOURS, oncall.FIRST_LOOK_LOG_AFTER_HOURS]},
        "runs_per_alert": a.runs, "temperature": a.temperature, "seeds": [7 + r for r in range(a.runs)],
        "alerts": {k: {kk: vv for kk, vv in v.items()} for k, v in oncall.ALERTS.items() if k in a.alerts},
        "rules": RULES, "models": results}, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
