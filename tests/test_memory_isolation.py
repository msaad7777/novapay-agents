"""The agent's memory must not hold the answer key, and every alert must have one."""

import importlib.util
import json
import re
from pathlib import Path

import pytest

from novapay_agents import memory, oncall
from novapay_agents.generate import ANSWER_KEY

REPO = Path(__file__).resolve().parents[1]


def _knowledge_text() -> str:
    return "\n".join(p.read_text() for p in sorted(memory.knowledge_dir().iterdir()) if p.is_file()).lower()


def test_knowledge_holds_no_answer_key_text_or_ids():
    text = _knowledge_text()
    items = [x for k in ("incidents", "decoys", "oncall_incidents", "oncall_decoys") for x in ANSWER_KEY[k]]
    for x in items:
        for field in ("root_cause", "why_fine", "symptom", "fix"):
            if field in x:
                assert x[field].lower() not in text, (x["id"], field)
        assert not re.search(rf"\b{x['id'].lower()}\b", text), x["id"]


def test_knowledge_folder_may_not_be_the_answer_key(monkeypatch, tmp_path):
    monkeypatch.setenv("NOVAPAY_KNOWLEDGE", str(tmp_path / "answer_key"))
    with pytest.raises(RuntimeError):
        memory.knowledge_dir()


def test_every_alert_has_an_answer_key_entry_and_a_rule():
    spec = importlib.util.spec_from_file_location("oncall_eval", REPO / "eval" / "oncall_eval.py")
    ev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ev)
    ids = {x["id"]: x for k in ("incidents", "decoys", "oncall_incidents", "oncall_decoys") for x in ANSWER_KEY[k]}
    for a, al in oncall.ALERTS.items():
        assert al["expect"] in ids, a
        if al["expect"].startswith("I"):
            # The rule must accept the answer key's own wording (I2's slice-1 rule also wants the
            # symptom, "disk full", which the key keeps in "symptom").
            x = ids[al["expect"]]
            assert ev.matches(al["expect"], x["root_cause"] + " " + x["symptom"]), a
    assert len(oncall.ALERTS) == 16
    assert sum(al["expect"].startswith("D") for al in oncall.ALERTS.values()) == 5


def test_governance_answer_key_items_unchanged():
    # eval/run.py scores these lists; slice 2 adds its own lists instead.
    assert [x["id"] for x in ANSWER_KEY["incidents"]] == ["I1", "I2", "I3"]
    assert [x["id"] for x in ANSWER_KEY["decoys"]] == ["D1", "D2", "D3"]
    json.dumps(ANSWER_KEY)
