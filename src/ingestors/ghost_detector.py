"""Native Evidence-Based Ghost-Job & Posting-Reality Engine.

Computes transparent, two-tier posting-reality signals directly from Relentless's own
PostgreSQL history (zero third-party API dependency):
  - Structural tier:
      1. evergreen_repost — role reposted >= 2 times in 90d or open > 60 days
      2. ats_absent       — aggregator listing absent from an employer's own direct ATS board
                            (strictly gated on >= 3 active direct-ATS postings so our own
                            coverage gaps are never misreported as employer ghosting!)
  - Outcome tier:
      3. silent_application — prior user application to this role/company went silent >= 21 days
                              with zero recruiter replies or outcome updates

Hedged verdict invariant:
  - Structural evidence alone can reach at most 'possible' (never 'likely').
  - 'likely' requires outcome evidence corroborated by at least one structural signal.
  - Closed postings return level='none' (already taken down).
"""

from __future__ import annotations

from datetime import UTC, datetime
import logging
import os
import re
from typing import Any

from src.db import get_connection
from src.dedupe import normalize_title

logger = logging.getLogger(__name__)

DIRECT_ATS_SOURCES: frozenset[str] = frozenset({
    "greenhouse",
    "lever",
    "ashby",
    "workday",
    "smartrecruiters",
    "recruitee",
    "workable",
    "pinpoint",
    "breezy",
    "bamboohr",
    "personio",
    "rippling",
    "gmail_ats_direct",
})

AGGREGATOR_SOURCES: frozenset[str] = frozenset({
    "linkedin",
    "indeed",
    "naukri",
    "glassdoor",
    "gmail_alert",
    "jobboards",
    "remotive",
    "arbeitnow",
    "himalayas",
})

MIN_DIRECT_ATS_BOARD_TITLES = 3
EVERGREEN_AGE_DAYS = 60.0
STALE_AGE_DAYS = 35.0
SILENCE_THRESHOLD_DAYS = 21.0


def _title_tokens(title: str) -> set[str]:
    norm = normalize_title(title)
    return {w for w in re.findall(r"[a-z0-9+#]+", norm) if len(w) >= 2}


def title_present_on_board(target_title: str, direct_board_titles: list[str]) -> bool:
    """Checks whether target_title matches any active direct-ATS title (exact canonical or >=67% token overlap)."""
    t_norm = normalize_title(target_title)
    t_toks = _title_tokens(target_title)
    if not t_norm or not t_toks:
        return True  # Unparseable title -> lean toward 'carried', never falsely accuse

    for cand in direct_board_titles:
        c_norm = normalize_title(cand)
        if not c_norm:
            continue
        if t_norm == c_norm:
            return True
        c_toks = _title_tokens(cand)
        if not c_toks:
            continue
        shorter = min(len(t_toks), len(c_toks))
        if shorter > 0 and (len(t_toks & c_toks) / shorter) >= (2.0 / 3.0):
            return True
    return False


def classify_ghost_evidence(
    *,
    age_days: float = 0.0,
    repost_count: int = 0,
    ats_cross_check: str = "no_coverage",
    silent_applied_days: float | None = None,
    is_closed: bool = False,
) -> dict[str, Any]:
    """Pure deterministic two-tier ghost-job and posting-reality classifier."""
    if repost_count >= 2 or age_days >= EVERGREEN_AGE_DAYS:
        reality = "likely-evergreen"
    elif age_days >= STALE_AGE_DAYS:
        reality = "stale"
    else:
        reality = "fresh"

    if is_closed:
        return {
            "level": "none",
            "reality": reality,
            "criteria": [],
            "structural_count": 0,
            "outcome_count": 0,
            "evidence": {
                "age_days": round(age_days, 1),
                "repost_count": repost_count,
                "ats_cross_check": ats_cross_check,
                "silent_applied_days": round(silent_applied_days, 1) if silent_applied_days is not None else None,
            },
        }

    structural: list[str] = []
    outcome: list[str] = []

    if reality == "likely-evergreen":
        structural.append("evergreen_repost")
    if ats_cross_check == "absent":
        structural.append("ats_absent")
    if silent_applied_days is not None and silent_applied_days >= SILENCE_THRESHOLD_DAYS:
        outcome.append("silent_application")

    # Hedged decision matrix: structural evidence alone NEVER produces 'likely'
    if outcome and structural:
        level = "likely"
    elif outcome or len(structural) >= 2:
        level = "possible"
    else:
        level = "none"

    return {
        "level": level,
        "reality": reality,
        "criteria": structural + outcome,
        "structural_count": len(structural),
        "outcome_count": len(outcome),
        "evidence": {
            "age_days": round(age_days, 1),
            "repost_count": repost_count,
            "ats_cross_check": ats_cross_check,
            "silent_applied_days": round(silent_applied_days, 1) if silent_applied_days is not None else None,
        },
    }


def evaluate_job_ghost_signal(job: dict[str, Any], conn=None) -> dict[str, Any]:
    """Evaluates native ghost-job & posting-reality evidence for a job from PostgreSQL history."""
    if job.get("closed_at"):
        return classify_ghost_evidence(is_closed=True)

    company = str(job.get("company") or "").strip()
    title = str(job.get("title") or "").strip()
    source_ats = str(job.get("source_ats") or "").strip().lower()
    canonical = str(job.get("canonical_title") or normalize_title(title)).strip()

    if not company or not canonical:
        return classify_ghost_evidence()

    if conn is None and os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("RELENTLESS_TEST_LIVE_DB"):
        return classify_ghost_evidence()

    def _query(c) -> dict[str, Any]:
        age_days = 0.0
        repost_count = 0
        ats_cross_check = "no_coverage"
        silent_days: float | None = None
        now = datetime.now(UTC)

        with c.cursor() as cur:
            # 1. Repost count & earliest discovery over rolling 90-day window
            try:
                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt, MIN(discovered_at) AS first_seen
                    FROM jobs
                    WHERE LOWER(company) = LOWER(%s)
                      AND canonical_title = %s
                      AND discovered_at > NOW() - INTERVAL '90 days';
                    """,
                    (company, canonical),
                )
                row = cur.fetchone()
                if row:
                    cnt = int(row.get("cnt") or 0)
                    repost_count = max(0, cnt - 1)
                    fs = row.get("first_seen")
                    if fs is not None:
                        if fs.tzinfo is None:
                            fs = fs.replace(tzinfo=UTC)
                        age_days = max(0.0, (now - fs).total_seconds() / 86400.0)
            except Exception:
                if hasattr(c, "rollback"):
                    c.rollback()

            # 2. Direct-ATS cross-check for aggregator postings (gated by >= MIN_DIRECT_ATS_BOARD_TITLES)
            if source_ats in AGGREGATOR_SOURCES or source_ats not in DIRECT_ATS_SOURCES:
                try:
                    cur.execute(
                        """
                        SELECT title
                        FROM jobs
                        WHERE LOWER(company) = LOWER(%s)
                          AND LOWER(source_ats) = ANY(%s)
                          AND closed_at IS NULL
                          AND COALESCE(last_seen_at, discovered_at) > NOW() - INTERVAL '14 days';
                        """,
                        (company, list(DIRECT_ATS_SOURCES)),
                    )
                    direct_titles = [str(r["title"]) for r in cur.fetchall() if r.get("title")]
                    if len(direct_titles) >= MIN_DIRECT_ATS_BOARD_TITLES:
                        ats_cross_check = "present" if title_present_on_board(title, direct_titles) else "absent"
                except Exception:
                    if hasattr(c, "rollback"):
                        c.rollback()

            # 3. Silent prior application outcome check
            try:
                cur.execute(
                    """
                    SELECT MIN(j.human_action_at) AS oldest_applied
                    FROM jobs j
                    LEFT JOIN recruiter_reply_emails r ON r.job_id = j.id
                    WHERE LOWER(j.company) = LOWER(%s)
                      AND j.canonical_title = %s
                      AND j.human_action = 'APPLIED'
                      AND COALESCE(j.outcome_status, 'PENDING') = 'PENDING'
                      AND r.message_id IS NULL;
                    """,
                    (company, canonical),
                )
                srow = cur.fetchone()
                if srow and srow.get("oldest_applied") is not None:
                    oa = srow["oldest_applied"]
                    if oa.tzinfo is None:
                        oa = oa.replace(tzinfo=UTC)
                    silent_days = max(0.0, (now - oa).total_seconds() / 86400.0)
            except Exception:
                if hasattr(c, "rollback"):
                    c.rollback()

        return classify_ghost_evidence(
            age_days=age_days,
            repost_count=repost_count,
            ats_cross_check=ats_cross_check,
            silent_applied_days=silent_days,
            is_closed=False,
        )

    if conn is not None:
        return _query(conn)
    try:
        with get_connection() as c:
            return _query(c)
    except Exception as e:
        logger.debug("Ghost-signal DB evaluation skipped for %s/%s: %s", company, title, e)
        return classify_ghost_evidence()
