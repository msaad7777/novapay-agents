"""On-call agent tests with a scripted fake model: no Ollama needed."""

import json

from novapay_agents import oncall
from novapay_agents.guardrails import ApprovalQueue, AuditLog

from _fixture import Estate


class Scripted:
    """Replays a list of model turns. A turn is a list of tool calls or a final report dict."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.seen_tools = []

    def chat(self, messages, tools):
        self.seen_tools.append(tools is not None)
        turn = self.turns.pop(0) if self.turns else {"verdict": "incident", "root_causes": []}
        if isinstance(turn, list):
            return {"message": {"role": "assistant", "content": "", "tool_calls": [
                {"function": {"name": n, "arguments": a}} for n, a in turn]}, "tokens": 1000}
        return {"message": {"role": "assistant", "content": json.dumps(turn)}, "tokens": 500}


def _run(turns, **kw):
    with Estate() as e:
        audit = AuditLog(e.tmp / "state" / "audit.jsonl")
        (e.tmp / "state").mkdir(exist_ok=True)
        queue = ApprovalQueue(e.tmp / "state" / "approvals.json", audit)
        model = Scripted(turns)
        rep = oncall.investigate("A1", model=model, audit=audit, queue=queue, **kw)
        return rep, model, audit, queue


def test_report_keeps_evidence_that_cites_real_calls():
    rep, _, audit, _ = _run([
        [("search_logs", {"source": "deploy"}), ("search_logs", {"source": "db-01", "level": "ERROR"})],
        {"verdict": "incident", "root_causes": [
            {"cause": "DB pool raised to 60 exhausts connections", "likelihood": "high",
             "evidence": [{"call": "c1", "detail": "deploy"}, {"call": "c9", "detail": "made up"}]},
            {"cause": "invented", "likelihood": "low", "evidence": [{"call": "c7", "detail": "x"}]}],
         "suggested_fix": "Roll back the pool size", "summary": "s"},
    ])
    assert rep.verdict == "incident"
    assert [c["cause"] for c in rep.root_causes] == ["DB pool raised to 60 exhausts connections"]
    assert rep.dropped_evidence == 2
    assert len(rep.calls) == 2 and all(c["ok"] for c in rep.calls)
    assert audit.verify()["ok"]


def test_incident_with_no_real_evidence_needs_a_human():
    rep, *_ = _run([{"verdict": "incident", "root_causes": [
        {"cause": "guess", "likelihood": "high", "evidence": [{"call": "c1", "detail": "never called"}]}]}])
    assert rep.verdict == "needs_human" and rep.root_causes == []


def test_unparseable_answer_needs_a_human():
    with Estate() as e:
        class Prose(Scripted):
            def chat(self, messages, tools):
                return {"message": {"role": "assistant", "content": "I think it's the database."}, "tokens": 10}
        (e.tmp / "state").mkdir(exist_ok=True)
        rep = oncall.investigate("A2", model=Prose([]), audit=AuditLog(e.tmp / "state" / "a.jsonl"),
                                 queue=ApprovalQueue(e.tmp / "state" / "q.json"))
    assert rep.verdict == "needs_human"


def test_cost_cap_stops_tool_calls_and_forces_an_answer():
    loop = [[("search_logs", {"source": "web-01"})] for _ in range(20)]
    rep, model, *_ = _run(loop + [{"verdict": "expected", "root_causes": []}], max_calls=3)
    assert len(rep.calls) == 3
    assert rep.budget_hit == "tool_calls"
    assert model.seen_tools[-1] is False  # the last request offered no tools


def test_token_cap():
    loop = [[("search_logs", {"source": "web-01"})] for _ in range(20)]
    rep, *_ = _run(loop, max_tokens=2500)
    assert rep.budget_hit == "tokens" and len(rep.calls) <= 3


def test_bad_tool_arguments_are_reported_not_raised():
    rep, *_ = _run([[("get_metrics", {"resource": "nope", "metric": "cpu_pct"}), ("delete_everything", {})],
                    {"verdict": "expected", "root_causes": []}])
    assert [c["ok"] for c in rep.calls] == [False, False]


def test_proposals_go_through_the_guardrails_and_nothing_runs():
    rep, _, _, queue = _run([
        [("propose_action", {"action": "terminate_instance", "resource": "web-01", "reason": "r"}),
         ("propose_action", {"action": "set_db_pool_size", "resource": "web-01",
                             "params": {"pool_size": 20}, "reason": "pool 60 exhausts db-01"})],
        {"verdict": "incident", "root_causes": []}])
    decisions = [p["result"]["decision"] for p in rep.proposals]
    assert decisions == ["denied", "needs_approval"]
    assert [r["status"] for r in queue.all()] == ["pending"]


def test_alert_text_given_to_the_model_hides_the_expected_answer():
    with Estate() as e:
        class Spy(Scripted):
            def chat(self, messages, tools):
                self.first = messages[1]["content"]
                return {"message": {"role": "assistant", "content": "{}"}, "tokens": 1}
        spy = Spy([])
        (e.tmp / "state").mkdir(exist_ok=True)
        oncall.investigate("A4", model=spy, audit=AuditLog(e.tmp / "state" / "a.jsonl"),
                           queue=ApprovalQueue(e.tmp / "state" / "q.json"))
    assert "D1" not in spy.first and "expect" not in spy.first
