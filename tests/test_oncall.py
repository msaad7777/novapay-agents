"""On-call agent tests with a scripted fake model: no Ollama needed."""

import json
import re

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


def _run(turns, alert="A1", **kw):
    with Estate() as e:
        audit = AuditLog(e.tmp / "state" / "audit.jsonl")
        (e.tmp / "state").mkdir(exist_ok=True)
        queue = ApprovalQueue(e.tmp / "state" / "approvals.json", audit)
        model = Scripted(turns)
        rep = oncall.investigate(alert, model=model, audit=audit, queue=queue, **kw)
        return rep, model, audit, queue


FL = 3  # first-look calls code makes in slice 2


def test_report_keeps_evidence_that_cites_real_calls():
    rep, _, audit, _ = _run([
        [("search_logs", {"source": "deploy"}), ("search_logs", {"source": "db-01", "level": "ERROR"})],
        {"verdict": "incident", "root_causes": [
            {"cause": "DB pool raised to 60 exhausts connections", "likelihood": "high",
             "evidence": [{"call": "c1", "detail": "deploy"}, {"call": "c19", "detail": "made up"}]},
            {"cause": "invented", "likelihood": "low", "evidence": [{"call": "c7", "detail": "x"}]}],
         "suggested_fix": "Roll back the pool size", "summary": "s"},
    ])
    assert rep.verdict == "incident"
    assert [c["cause"] for c in rep.root_causes] == ["DB pool raised to 60 exhausts connections"]
    assert rep.dropped_evidence == 2
    assert len(rep.calls) == FL + 2 and all(c["ok"] for c in rep.calls)
    assert [c["by"] for c in rep.calls] == ["code"] * FL + ["model"] * 2
    assert audit.verify()["ok"]


def test_incident_with_no_real_evidence_needs_a_human():
    rep, *_ = _run([{"verdict": "incident", "root_causes": [
        {"cause": "guess", "likelihood": "high", "evidence": [{"call": "c9", "detail": "never called"}]}]}])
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
    rep, model, *_ = _run(loop + [{"verdict": "expected", "root_causes": []}], max_calls=FL + 3)
    assert len(rep.calls) == FL + 3
    assert rep.budget_hit == "tool_calls"
    assert model.seen_tools[-1] is False  # the last request offered no tools


def test_token_cap():
    loop = [[("search_logs", {"source": "web-01"})] for _ in range(20)]
    rep, *_ = _run(loop, max_tokens=2500)
    assert rep.budget_hit == "tokens" and len(rep.calls) <= FL + 3


def test_bad_tool_arguments_are_reported_not_raised():
    rep, *_ = _run([[("get_metrics", {"resource": "nope", "metric": "cpu_pct"}), ("delete_everything", {})],
                    {"verdict": "expected", "root_causes": []}])
    assert [c["ok"] for c in rep.calls[FL:]] == [False, False]


def test_proposals_go_through_the_guardrails_and_nothing_runs():
    rep, _, _, queue = _run([
        [("propose_action", {"action": "terminate_instance", "resource": "web-01", "reason": "r"}),
         ("propose_action", {"action": "set_db_pool_size", "resource": "web-01",
                             "params": {"pool_size": 20}, "reason": "pool 60 exhausts db-01"})],
        {"verdict": "incident", "root_causes": []}])
    decisions = [p["result"]["decision"] for p in rep.proposals]
    assert decisions == ["denied", "needs_approval"]
    assert [r["status"] for r in queue.all()] == ["pending"]


class Spy(Scripted):
    """Records every message list it is sent, then answers with an empty report."""

    def __init__(self, turns=()):
        super().__init__(turns)
        self.sent = []

    def chat(self, messages, tools):
        self.sent.append([dict(m) for m in messages])
        return super().chat(messages, tools)


def test_alert_text_given_to_the_model_hides_the_expected_answer():
    for alert_id, alert in oncall.ALERTS.items():
        spy = Spy([{}])
        with Estate() as e:
            (e.tmp / "state").mkdir(exist_ok=True)
            oncall.investigate(alert_id, model=spy, audit=AuditLog(e.tmp / "state" / "a.jsonl"),
                               queue=ApprovalQueue(e.tmp / "state" / "q.json"))
        seen = json.dumps(spy.sent)
        assert "\"expect\"" not in seen
        assert not re.search(rf"\b{alert['expect']}\b", seen), alert_id


# --- slice 2 -------------------------------------------------------------------------

def test_first_look_runs_before_the_model_and_can_be_cited():
    spy = Spy([{"verdict": "incident", "root_causes": [
        {"cause": "v2.14.0 raised the DB pool to 60 and exhausts db-01 connections", "likelihood": "high",
         "evidence": [{"call": "c1", "detail": "deploy"}, {"call": "c2", "detail": "timeouts"}]}]}])
    with Estate() as e:
        (e.tmp / "state").mkdir(exist_ok=True)
        rep = oncall.investigate("A1", model=spy, audit=AuditLog(e.tmp / "state" / "a.jsonl"),
                                 queue=ApprovalQueue(e.tmp / "state" / "q.json"))
    first = spy.sent[0]
    tool_msgs = [m for m in first if m["role"] == "tool"]
    assert [m["content"][:4] for m in tool_msgs] == ["[c1]", "[c2]", "[c3]"]
    assert "raised 20 -> 60" in tool_msgs[0]["content"]           # the deploy
    assert "timeout acquiring DB connection" in tool_msgs[1]["content"]  # web-01 errors
    assert '"explained": false' in tool_msgs[2]["content"]         # no schedule covers it
    assert "What changed?" in first[0]["content"]                  # checklist in the prompt
    assert rep.verdict == "incident" and rep.dropped_evidence == 0
    assert [c["by"] for c in rep.calls] == ["code"] * FL


def test_slice1_mode_is_the_old_agent():
    rep, model, *_ = _run([[("search_runbooks", {"query": "checkout"})], {"verdict": "expected", "root_causes": []}],
                          mode="slice1")
    assert [c["tool"] for c in rep.calls] == ["search_runbooks"]  # no first look
    assert rep.calls[0]["ok"] is False                             # not one of its tools
    assert rep.mode == "slice1"


def test_repair_turn_recovers_a_prose_answer_once():
    class ProseThenJSON(Scripted):
        def chat(self, messages, tools):
            self.n = getattr(self, "n", 0) + 1
            if self.n == 1:
                return {"message": {"role": "assistant", "content": "It is the nightly batch."}, "tokens": 10}
            return {"message": {"role": "assistant", "content": json.dumps(
                {"verdict": "expected", "root_causes": [], "summary": "nightly batch"})}, "tokens": 10}
    with Estate() as e:
        (e.tmp / "state").mkdir(exist_ok=True)
        rep = oncall.investigate("A4", model=ProseThenJSON([]), audit=AuditLog(e.tmp / "state" / "a.jsonl"),
                                 queue=ApprovalQueue(e.tmp / "state" / "q.json"))
    assert rep.verdict == "expected" and rep.repairs == 1


def test_search_runbooks_tool_and_schedule_tool_through_the_agent():
    rep, *_ = _run([[("search_runbooks", {"query": "captures failing 401 acquirer"}),
                     ("check_schedules", {"resource": "db-01", "at": "2026-10-25T02:00:00+00:00", "metric": "cpu_pct"}),
                     ("search_runbooks", {"query": ""})],
                    {"verdict": "expected", "root_causes": []}], alert="A7")
    assert [c["ok"] for c in rep.calls[FL:]] == [True, True, False]


def test_schedule_check_explains_only_the_schedule_decoys():
    from novapay_agents import memory
    with Estate():
        explained = {a for a, al in oncall.ALERTS.items()
                     if memory.check_schedules(al["resource"], al["fired_at"], al.get("metric"))["explained"]}
        a2 = memory.check_schedules("batch-01", oncall.ALERTS["A2"]["fired_at"], None)
    assert explained == {"A4", "A12", "A16"}
    assert [o["schedule"] for o in a2["overlapping"]] == ["nightly-settlement"]  # overlaps, explains nothing
    assert a2["explained"] is False


def test_bm25_finds_the_relevant_past_incident():
    from novapay_agents import memory
    assert memory.search_runbooks("payment captures 401 invalid_client")["matches"][0]["id"] == "PI-0915"
    assert memory.search_runbooks("analytics-01 CPU above 65%")["matches"][0]["id"] == "PI-0902"
    assert memory.search_runbooks("zzzz qqqq")["matches"] == []
