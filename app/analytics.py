"""
Combines peer-group assessment sheets (weighted higher, since they're the real exam-like
signal) with in-app practice sessions into one recency-decayed picture of where performance is
weakest — used both to render the "My Progress" screen and to bias fresh case generation toward
domains/topics that actually need the reps, with recent performance mattering most given the
~2-month runway to the real exam.
"""
import math
from datetime import date, datetime

from app.db import all_graded_sessions, all_peer_feedback_sessions
from pipeline.pipeline_config import EXAM_DOMAIN_POOL

PEER_WEIGHT_MULTIPLIER = 3.0
IN_APP_WEIGHT_MULTIPLIER = 1.0
HALF_LIFE_DAYS = 21.0


def _parse_date(s: str) -> date:
    return datetime.fromisoformat(s[:10]).date()


def _decay(session_date: date, today: date | None = None) -> float:
    today = today or date.today()
    days_ago = max(0, (today - session_date).days)
    return 0.5 ** (days_ago / HALF_LIFE_DAYS)


def build_timeline() -> dict:
    """Chronological score series from both sources, for the progress chart."""
    peer_points = []
    for s in all_peer_feedback_sessions():
        if s["global_rating_score"] is None:
            continue
        peer_points.append(
            {
                "date": s["session_date"],
                "score": round(s["global_rating_score"] / 3.0 * 100, 1),
                "label": s["topic"] or s["source_file"],
                "source": "peer",
            }
        )

    app_points = []
    for s in all_graded_sessions():
        app_points.append(
            {
                "date": s["graded_at"][:10],
                "score": round(s["overall_pct"], 1),
                "label": s["domain"] or s["case_id"],
                "source": "app",
            }
        )

    return {"peer": peer_points, "app": app_points}


def domain_weakness_scores() -> dict:
    """Weighted-average weakness (0=strong, 1=weak) per canonical exam domain, blending peer
    feedback (weighted higher) and in-app sessions, both recency-decayed. Domains with no data
    at all are simply absent from the result — callers should treat that as 'unknown', not
    'strong'."""
    weighted_deficit = {d: 0.0 for d in EXAM_DOMAIN_POOL}
    total_weight = {d: 0.0 for d in EXAM_DOMAIN_POOL}

    for s in all_peer_feedback_sessions():
        try:
            session_date = _parse_date(s["session_date"])
        except ValueError:
            continue
        w = PEER_WEIGHT_MULTIPLIER * _decay(session_date)
        for dr in s["domain_ratings"]:
            score = dr.get("rating_score")
            domain = dr.get("domain")
            if score is None or domain not in weighted_deficit:
                continue
            normalized = score / 3.0
            weighted_deficit[domain] += w * (1 - normalized)
            total_weight[domain] += w

    for s in all_graded_sessions():
        try:
            session_date = _parse_date(s["graded_at"])
        except ValueError:
            continue
        w = IN_APP_WEIGHT_MULTIPLIER * _decay(session_date)
        for domain, pct in s["per_domain_pct"].items():
            if domain not in weighted_deficit:
                continue
            normalized = pct / 100.0
            weighted_deficit[domain] += w * (1 - normalized)
            total_weight[domain] += w

    return {
        d: round(weighted_deficit[d] / total_weight[d], 3)
        for d in EXAM_DOMAIN_POOL
        if total_weight[d] > 0
    }


def recent_weaknesses(limit: int = 15) -> list[dict]:
    """Most heavily-weighted (recent + peer-sourced favoured) specific weakness call-outs, for
    display and for feeding the generation prompt's priority guidance."""
    items = []
    for s in all_peer_feedback_sessions():
        try:
            session_date = _parse_date(s["session_date"])
        except ValueError:
            continue
        w = PEER_WEIGHT_MULTIPLIER * _decay(session_date)
        for text in s["weaknesses"]:
            items.append({"text": text, "date": s["session_date"], "topic": s["topic"], "source": "peer", "weight": w})

    for s in all_graded_sessions():
        try:
            session_date = _parse_date(s["graded_at"])
        except ValueError:
            continue
        w = IN_APP_WEIGHT_MULTIPLIER * _decay(session_date)
        for text in s["remember_list"]:
            items.append({"text": text, "date": s["graded_at"][:10], "topic": s["domain"], "source": "app", "weight": w})

    items.sort(key=lambda x: x["weight"], reverse=True)
    return items[:limit]


def generation_guidance_text() -> str:
    """Priority guidance block for generation prompts — weakest domains plus the top specific,
    recency-weighted call-outs. Replaces the old static feedback_analysis.json approach."""
    weakness = domain_weakness_scores()
    if not weakness:
        return ""

    ranked = sorted(weakness.items(), key=lambda kv: kv[1], reverse=True)
    weak_domains = [d for d, score in ranked if score > 0.4][:3]

    top_weaknesses = recent_weaknesses(limit=8)

    lines = ["PRIORITY GUIDANCE (from peer-assessed practice sessions and in-app history, recency-weighted):"]
    if weak_domains:
        lines.append("Weakest exam domains right now: " + ", ".join(weak_domains))
    if top_weaknesses:
        lines.append("Recent specific weaknesses to target (most recent/highest-weight first):")
        lines.extend(f"- [{w['source']}, {w['date']}] {w['text']}" for w in top_weaknesses)
    return "\n".join(lines)


def weighted_exam_domains(count: int = 3) -> list[str]:
    """Weighted sample (without replacement) of exam domains biased toward weaker ones — used
    when the caller doesn't pin exam_domains explicitly, so fresh generation actually targets
    what needs the reps instead of picking uniformly at random."""
    import random

    weakness = domain_weakness_scores()
    pool = list(EXAM_DOMAIN_POOL)
    weights = [weakness.get(d, 0.5) + 0.1 for d in pool]  # unseen domains get a mid-range default

    chosen = []
    remaining_pool, remaining_weights = pool[:], weights[:]
    for _ in range(min(count, len(pool))):
        total = sum(remaining_weights)
        r = random.uniform(0, total)
        upto = 0.0
        for i, w in enumerate(remaining_weights):
            upto += w
            if upto >= r:
                chosen.append(remaining_pool.pop(i))
                remaining_weights.pop(i)
                break
    return chosen
