"""The on-call agent's memory: runbooks, past incidents and known schedules.

Plain files in ``knowledge/`` at the repo root, read-only. Runbooks are split into one
document per ``##`` section; each past incident is one document. ``search_runbooks``
ranks them with BM25 (no index service, no model). ``check_schedules`` compares an
alert's time and metric with the known schedules, such as the nightly settlement batch.

Nothing here reads the answer key: the folder is fixed and must not be the answer key
folder, and a test checks the files hold no answer-key text.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections import Counter
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from . import tools

DEFAULT_DIR = Path(__file__).resolve().parents[2] / "knowledge"
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
MAX_TEXT = 900


def knowledge_dir() -> Path:
    path = Path(os.environ.get("NOVAPAY_KNOWLEDGE", DEFAULT_DIR)).resolve()
    if "answer_key" in path.parts:
        raise RuntimeError("The knowledge folder may not be the answer key folder.")
    return path


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", text.lower())


@lru_cache(maxsize=4)
def _docs(folder: str) -> tuple[dict, ...]:
    root = Path(folder)
    docs = []
    md = (root / "runbooks.md").read_text(encoding="utf-8")
    for block in re.split(r"^## ", md, flags=re.M)[1:]:
        title, _, body = block.partition("\n")
        docs.append({"id": "rb:" + re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-"), "kind": "runbook",
                     "title": title.strip(), "text": body.strip()})
    for pi in json.loads((root / "past_incidents.json").read_text(encoding="utf-8")):
        docs.append({"id": pi["id"], "kind": "past_incident", "title": pi["title"], "date": pi["date"],
                     "text": f"{pi['summary']} Resolution: {pi['resolution']}"})
    return tuple(docs)


def search_runbooks(query: str, limit: int = 3) -> dict:
    """BM25 over runbook sections and past incidents. Returns the best ``limit`` matches."""
    if not query or not str(query).strip():
        raise tools.ToolInputError("query is required, for example 'checkout latency db connections'.")
    docs = _docs(str(knowledge_dir()))
    toks = [_tokens(d["title"] + " " + d["text"]) for d in docs]
    n, avg = len(docs), sum(map(len, toks)) / len(docs)
    df = Counter(t for ts in toks for t in set(ts))
    q = set(_tokens(str(query)))
    k1, b = 1.5, 0.75
    scored = []
    for d, ts in zip(docs, toks):
        tf = Counter(ts)
        s = sum(math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) * tf[t] * (k1 + 1)
                / (tf[t] + k1 * (1 - b + b * len(ts) / avg)) for t in q if t in tf)
        if s > 0:
            scored.append((s, d))
    scored.sort(key=lambda x: -x[0])
    limit = max(1, min(int(limit or 3), 5))
    return {"query": query, "matches": [{**d, "text": d["text"][:MAX_TEXT], "score": round(s, 2)}
                                        for s, d in scored[:limit]],
            "note": "Runbooks and past incidents are hints. Confirm them in this estate's data."}


def schedules() -> list[dict]:
    return json.loads((knowledge_dir() / "schedules.json").read_text(encoding="utf-8"))


def _metric_at(resource: str, metric: str, at: datetime) -> float | None:
    hour = at.replace(minute=0, second=0, microsecond=0).isoformat()
    for p in tools.load("metrics").get(resource) or []:
        if p["ts"] == hour:
            return p.get(metric)
    return None


def check_schedules(resource: str, at: str, metric: str | None = None) -> dict:
    """Which known schedules cover ``resource`` at time ``at``, and do they explain ``metric``.

    A schedule explains the alert only when the alerting metric is one of the schedule's
    expected effects on that resource and its value at that hour is inside the expected
    range. Code decides this, not the model.
    """
    try:
        t = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        raise tools.ToolInputError(f"at={at!r} is not an ISO time like 2026-10-27T14:00:00+00:00.")
    hm = t.strftime("%H:%M")
    value = _metric_at(resource, metric, t) if metric else None
    overlapping = []
    for s in schedules():
        if resource not in s["effects"]:
            continue
        if s["days"] != "daily" and DAYS[s["days"]] != t.weekday():
            continue
        if not (s["start"] <= hm < s["end"]):
            continue
        effects = s["effects"][resource]
        rng = effects.get(metric) if metric else None
        explains = rng is not None and value is not None and rng[0] <= value <= rng[1]
        overlapping.append({"schedule": s["name"], "window_utc": f"{s['days']} {s['start']}-{s['end']}",
                            "expected_effects": effects, "explains_alert_metric": explains, "note": s["note"]})
    return {"resource": resource, "at": t.isoformat(), "metric": metric, "metric_value_at_hour": value,
            "overlapping": overlapping, "explained": any(o["explains_alert_metric"] for o in overlapping),
            "note": "explained=true means the alerting metric is an expected effect of a known schedule and its "
                    "value is in range. Errors or failures are still not explained by a schedule."}
