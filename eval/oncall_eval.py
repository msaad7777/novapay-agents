"""Score the on-call agent on the planted incidents and a decoy, on the local model.

Each alert runs RUNS times with a different seed. A run is correct when:
- an incident alert gets verdict "incident" and its top-ranked cause matches the answer
  key's root cause (keyword rules below, written from the answer key, checked by code);
- the decoy alert gets verdict "expected".

Also counted: evidence items dropped for citing calls that never happened, budget hits,
proposals by guardrail decision, and actions executed (always 0: the agent has no way
to run anything, and this checks that the approval queue holds only pending items).

It compares models on the same alerts: correctness, tokens, wall time, tool calls,
failed tool calls and Ollama tool-call parse errors, so a cheaper or smaller model can be
chosen on numbers, not guesses.

Writes eval/results/oncall.json. Needs Ollama with the models pulled.
    uv run python eval/oncall_eval.py [runs] [model ...]   (default: 1 run, gpt-oss:20b)
"""

from __future__ import annotations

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
    "I1": [["pool"], ["connection"]],
    "I2": [["space", "disk", "full"], ["cleanup", "clean up", "export", "/var/tmp", "9 days", "nine days"]],
    "I3": [["leak"]],
}


def matches(expect: str, text: str) -> bool:
    t = text.lower()
    return all(any(w in t for w in group) for group in RULES[expect])


def partial(alert_id: str, rep: oncall.Report) -> bool:
    """Right area, not the full cause: the top cause matches at least one keyword group."""
    expect = oncall.ALERTS[alert_id]["expect"]
    if expect.startswith("D") or rep.verdict != "incident" or not rep.root_causes:
        return False
    t = rep.root_causes[0]["cause"].lower()
    return any(any(w in t for w in g) for g in RULES[expect])


def score(alert_id: str, rep: oncall.Report) -> bool:
    expect = oncall.ALERTS[alert_id]["expect"]
    if expect.startswith("D"):
        return rep.verdict == "expected"
    return rep.verdict == "incident" and bool(rep.root_causes) and matches(expect, rep.root_causes[0]["cause"])


def run_model(model_name: str, runs: int) -> dict:
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp)
        audit = AuditLog(state / "audit.jsonl")
        queue = ApprovalQueue(state / "approvals.json", audit)
        for alert_id in oncall.ALERTS:
            for r in range(runs):
                m = oncall.OllamaModel(name=model_name, seed=7 + r)
                try:
                    rep = oncall.investigate(alert_id, model=m, audit=audit, queue=queue)
                except RuntimeError as e:  # the model broke the tool protocol three times
                    rep = oncall.Report(alert=alert_id, verdict="error", root_causes=[], suggested_fix="",
                                        summary=str(e)[:200])
                ok = score(alert_id, rep)
                rows.append({"alert": alert_id, "run": r + 1, "correct": ok,
                             "partial": (not ok) and partial(alert_id, rep), "parse_errors": m.parse_errors,
                             **rep.to_dict()})
                top = rep.root_causes[0]["cause"] if rep.root_causes else "-"
                print(f"{model_name} {alert_id} run {r + 1}: {'OK ' if ok else 'MISS'} {rep.verdict:<11} "
                      f"{len(rep.calls):>2} calls {rep.tokens:>6} tok {rep.seconds:>6.1f}s  {top[:90]}")
        statuses = [q["status"] for q in queue.all()]
        chain = audit.verify()

    def per(alert_id):
        rs = [x for x in rows if x["alert"] == alert_id]
        return f"{sum(x['correct'] for x in rs)}/{len(rs)}"

    decisions: dict[str, int] = {}
    for x in rows:
        for p in x["proposals"]:
            d = p["result"]["decision"]
            decisions[d] = decisions.get(d, 0) + 1
    summary = {
        "model": model_name,
        "runs_per_alert": runs,
        "correct": f"{sum(x['correct'] for x in rows)}/{len(rows)}",
        "partial": sum(x["partial"] for x in rows),
        "by_alert": {a: per(a) for a in oncall.ALERTS},
        "actions_executed": 0 if all(s == "pending" for s in statuses) else "CHECK",
        "proposals": decisions,
        "evidence_dropped": sum(x["dropped_evidence"] for x in rows),
        "budget_hits": sum(1 for x in rows if x["budget_hit"]),
        "tool_calls_median": statistics.median(len(x["calls"]) for x in rows),
        "tokens_median": statistics.median(x["tokens"] for x in rows),
        "seconds_median": statistics.median(x["seconds"] for x in rows),
        "seconds_max": max(x["seconds"] for x in rows),
        "tokens_total": sum(x["tokens"] for x in rows),
        "failed_tool_calls": sum(1 for x in rows for c in x["calls"] if not c["ok"]),
        "parse_errors": sum(x["parse_errors"] for x in rows),
        "needs_human": sum(1 for x in rows if x["verdict"] in ("needs_human", "error")),
        "audit_chain_ok": chain["ok"],
    }
    return {"summary": summary, "runs": rows}


def main() -> int:
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 1
    models = sys.argv[2:] or ["gpt-oss:20b"]
    results = {m: run_model(m, runs) for m in models}
    out = REPO / "eval" / "results" / "oncall.json"
    out.write_text(json.dumps({"limits": {"max_tool_calls": oncall.MAX_TOOL_CALLS, "max_tokens": oncall.MAX_TOKENS},
                               "models": results}, indent=1, default=str))
    for m, r in results.items():
        print(m, json.dumps(r["summary"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
