"""Phase v5 verification tests (100% native direct-ATS architecture):
1. Six new direct public ATS connectors (Workable, Pinpoint, Breezy, BambooHR, Personio, Rippling) + Himalayas + shared-host Workday
2. 12-platform ATS URL recognizer & live-probing native Board Harvester
3. Native two-tier structural & outcome Ghost-Job / Posting-Reality Engine
4. Deterministic CV fact-grounding (ungrounded numbers, cross-employer leaks, duplicate bullets)
5. Post-apply Gmail recruiter reply tracking (ATS relay/pseudo-name guard, post-interview rejection, monotonic advancement)
6. ATS FetchNew incremental hydration & soft-close liveness safety invariants
7. Multilingual sensitive / government-ID / residency field park guard & Human Gate escalation
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json

import httpx
from playwright.async_api import async_playwright
import pytest
import respx

from src.apply.llm_form_agent import (
    classify_guarded_field,
    find_parked_guarded_fields,
    plan_form_fill_with_llm,
    smart_fill_form_with_report,
)
from src.apply.runner import _run_prepare_browser_steps
from src.ingestors.ats_poller import poll_greenhouse, poll_workday
from src.ingestors.board_harvester import (
    extract_candidates_from_csv,
    extract_candidates_from_text,
    harvest_ats_boards,
)
from src.ingestors.common import mark_unseen_board_jobs_closed
from src.ingestors.extended_ats import (
    poll_bamboohr,
    poll_breezy,
    poll_himalayas,
    poll_personio,
    poll_pinpoint,
    poll_rippling,
    poll_workable,
)
from src.ingestors.ghost_detector import (
    classify_ghost_evidence,
    evaluate_job_ghost_signal,
    title_present_on_board,
)
from src.ingestors.gmail_replies import (
    apply_recruiter_reply_to_db,
    classify_recruiter_reply,
    match_reply_to_job,
    should_advance_outcome,
)
from src.ingestors.url_resolver import extract_ats_board_from_url
from src.tailor.resume_tailor import (
    check_preservation,
    extract_ungrounded_numbers,
    find_duplicate_bullets,
)


# ==============================================================================
# 1. Six New Native Direct ATS Connectors + Himalayas + Shared-Host Workday
# ==============================================================================
@pytest.mark.asyncio
async def test_extended_native_ats_connectors_workable_pinpoint_personio(monkeypatch):
    inserted = []
    closed_calls = []
    monkeypatch.setattr("src.ingestors.extended_ats.insert_job", lambda *a, **k: inserted.append((a, k)) or True)
    monkeypatch.setattr(
        "src.ingestors.extended_ats.mark_unseen_board_jobs_closed",
        lambda conn, plat, comp, ids: closed_calls.append((plat, comp, list(ids))) or 0,
    )
    monkeypatch.setattr("src.ingestors.ats_poller._get_board_health", lambda *a, **k: None)
    monkeypatch.setattr("src.ingestors.ats_poller._record_board_health", lambda *a, **k: None)

    now_iso = datetime.now(UTC).isoformat()

    with respx.mock:
        # 1a. Workable: merges duplicate multi-location rows under same shortcode!
        respx.get("https://apply.workable.com/api/v1/widget/accounts/acmeai?details=true").mock(
            return_value=httpx.Response(
                200,
                json={
                    "name": "AcmeAI",
                    "jobs": [
                        {
                            "shortcode": "ABC123",
                            "title": "Machine Learning Engineer",
                            "url": "https://apply.workable.com/acmeai/j/ABC123/",
                            "description": "<p>Build LLM agents with Python & PyTorch.</p>",
                            "published_on": now_iso[:10],
                            "city": "Bengaluru",
                            "country": "India",
                            "telecommuting": True,
                        },
                        {
                            "shortcode": "ABC123",
                            "title": "Machine Learning Engineer",
                            "url": "https://apply.workable.com/acmeai/j/ABC123/",
                            "description": "<p>Build LLM agents with Python & PyTorch.</p>",
                            "published_on": now_iso[:10],
                            "city": "Hyderabad",
                            "country": "India",
                            "telecommuting": True,
                        },
                    ],
                },
            )
        )

        # 1b. Pinpoint: joins split HTML sections cleanly
        respx.get("https://neuralco.pinpointhq.com/postings.json").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "pp-77",
                            "title": "AI Engineer",
                            "url": "https://neuralco.pinpointhq.com/en/postings/pp-77",
                            "description": "<p>Build GenAI workflows.</p>",
                            "key_responsibilities": "<p>Deploy FastAPI services.</p>",
                            "skills_knowledge_expertise": "<p>Python, Docker</p>",
                            "benefits": "",
                            "workplace_type": "remote",
                            "location": {"city": "", "province": "", "name": "Remote, Worldwide"},
                        }
                    ]
                },
            )
        )

        # 1c. Personio: XML feed with ?language=en fallback for blank body!
        personio_default_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <workzag-jobs>
          <position>
            <id>9001</id>
            <name>MLOps Engineer</name>
            <office>Remote, Worldwide</office>
            <createdAt>{now_iso}</createdAt>
            <jobDescriptions></jobDescriptions>
          </position>
        </workzag-jobs>"""
        personio_en_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <workzag-jobs>
          <position>
            <id>9001</id>
            <name>MLOps Engineer</name>
            <office>Remote, Worldwide</office>
            <createdAt>{now_iso}</createdAt>
            <jobDescriptions>
              <jobDescription><value>&lt;p&gt;Own PyTorch &amp; Docker inference pipelines.&lt;/p&gt;</value></jobDescription>
            </jobDescriptions>
          </position>
        </workzag-jobs>"""
        def _personio_side_effect(request: httpx.Request) -> httpx.Response:
            if request.url.params.get("language") == "en":
                return httpx.Response(200, text=personio_en_xml)
            return httpx.Response(200, text=personio_default_xml)

        respx.get("https://euroai.jobs.personio.com/xml").mock(
            side_effect=_personio_side_effect
        )

        async with httpx.AsyncClient() as client:
            n_wk = await poll_workable(client, None, "acmeai")
            n_pp = await poll_pinpoint(client, None, "neuralco")
            n_ps = await poll_personio(client, None, "euroai")

    assert n_wk == 1
    assert n_pp == 1
    assert n_ps == 1
    assert len(inserted) == 3
    # Workable merged both cities into one row
    assert "Bengaluru" in inserted[0][0][4] and "Hyderabad" in inserted[0][0][4]
    # Personio hydrated English fallback description
    assert "PyTorch" in inserted[2][0][6]
    assert {c[0] for c in closed_calls} == {"workable", "pinpoint", "personio"}


@pytest.mark.asyncio
async def test_extended_native_ats_detail_fetchnew_breezy_bamboohr_rippling_himalayas(monkeypatch):
    inserted = []
    registered = []
    monkeypatch.setattr("src.ingestors.extended_ats.insert_job", lambda *a, **k: inserted.append((a, k)) or True)
    monkeypatch.setattr("src.ingestors.extended_ats.mark_unseen_board_jobs_closed", lambda *a, **k: 0)
    monkeypatch.setattr("src.ingestors.extended_ats.register_discovered_board", lambda u: registered.append(u))
    monkeypatch.setattr(
        "src.ingestors.extended_ats.touch_existing_external_job",
        lambda conn, src, ext_id: ext_id == "seen-1",
    )
    monkeypatch.setattr("src.ingestors.ats_poller._get_board_health", lambda *a, **k: None)
    health_rec = []
    monkeypatch.setattr(
        "src.ingestors.ats_poller._record_board_health",
        lambda *a, **k: health_rec.append(a),
    )

    now_iso = datetime.now(UTC).isoformat()

    with respx.mock:
        # 1. Breezy: skips 'seen-1' without detail HTML fetch, hydrates 'new-2' via ld+json!
        respx.get("https://visionlab.breezy.hr/json").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "id": "seen-1",
                        "name": "AI Engineer",
                        "url": "https://visionlab.breezy.hr/p/seen-1",
                        "location": {"city": "", "country": {"name": "India"}, "is_remote": True},
                        "published_date": now_iso,
                    },
                    {
                        "id": "new-2",
                        "name": "Computer Vision Engineer",
                        "url": "https://visionlab.breezy.hr/p/new-2",
                        "location": {"city": "", "country": {"name": "India"}, "is_remote": True},
                        "published_date": now_iso,
                    },
                ],
            )
        )
        breezy_seen_route = respx.get("https://visionlab.breezy.hr/p/seen-1").mock(return_value=httpx.Response(500))
        respx.get("https://visionlab.breezy.hr/p/new-2").mock(
            return_value=httpx.Response(
                200,
                text='<html><script type="application/ld+json">{"@type":"JobPosting","description":"<p>Deploy TensorRT CV models.</p>"}</script></html>',
            )
        )

        # 2. BambooHR: gone-redirect detection + live board with numeric locationType='1' (remote)
        respx.get("https://deadco.bamboohr.com/careers/list").mock(
            return_value=httpx.Response(302, headers={"Location": "https://www.bamboohr.com/"})
        )
        respx.get("https://www.bamboohr.com/").mock(return_value=httpx.Response(200, text="<html>home</html>"))

        respx.get("https://liveco.bamboohr.com/careers/list").mock(
            return_value=httpx.Response(
                200,
                json={
                    "result": [
                        {"id": "55", "jobOpeningName": "Python Backend Engineer", "isRemote": False, "locationType": "1"}
                    ]
                },
            )
        )
        respx.get("https://liveco.bamboohr.com/careers/55/detail").mock(
            return_value=httpx.Response(
                200,
                json={
                    "result": {
                        "jobOpening": {
                            "jobOpeningShareUrl": "https://liveco.bamboohr.com/careers/55",
                            "description": "<p>Build FastAPI microservices.</p>",
                            "datePosted": now_iso[:10],
                            "location": {"city": "", "state": "", "addressCountry": "India"},
                        }
                    }
                },
            )
        )

        # 3. Rippling ATS
        respx.get("https://ats.rippling.com/api/v1/board/fastai/jobs").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "uuid": "uuid-9",
                        "name": "LLM Engineer",
                        "url": "https://ats.rippling.com/fastai/jobs/uuid-9",
                        "workLocation": {"label": "Remote - Worldwide"},
                    }
                ],
            )
        )
        respx.get("https://ats.rippling.com/api/v1/board/fastai/jobs/uuid-9").mock(
            return_value=httpx.Response(
                200,
                json={"createdOn": now_iso, "description": {"role": "<p>Build agentic RAG pipelines.</p>"}},
            )
        )

        # 4. Himalayas remote feed (auto-registers embedded Greenhouse board!)
        respx.get("https://himalayas.app/jobs/api?limit=50").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "guid": "him-1",
                            "title": "AI Engineer",
                            "companyName": "CloudML",
                            "pubDate": int(datetime.now(UTC).timestamp()),
                            "locationRestrictions": [],
                            "description": "<p>Python & LangGraph</p>",
                            "applicationLink": "https://boards.greenhouse.io/cloudml/jobs/123",
                        }
                    ]
                },
            )
        )

        async with httpx.AsyncClient(follow_redirects=True) as client:
            n_bz = await poll_breezy(client, None, "visionlab")
            n_bh_dead = await poll_bamboohr(client, None, "deadco")
            n_bh_live = await poll_bamboohr(client, None, "liveco")
            n_rp = await poll_rippling(client, None, "fastai")
            n_hm = await poll_himalayas(client, None)

    assert breezy_seen_route.called is False
    assert n_bz == 1
    assert n_bh_dead == 0
    assert any(h[0] == "bamboohr" and h[1] == "deadco" and h[2] == 410 for h in health_rec)
    assert n_bh_live == 1
    assert n_rp == 1
    assert n_hm == 1
    assert "https://boards.greenhouse.io/cloudml/jobs/123" in registered


# ==============================================================================
# 2. 12-Platform ATS URL Recognizer & Native Live Board Harvester
# ==============================================================================
def test_url_recognizer_supports_all_12_direct_ats_platforms():
    cases = [
        ("https://boards.greenhouse.io/stripe/jobs/123", "greenhouse", "stripe"),
        ("https://job-boards.eu.greenhouse.io/mistral/jobs/9", "greenhouse", "mistral"),
        ("https://jobs.lever.co/groww/uuid-1", "lever", "groww"),
        ("https://jobs.ashbyhq.com/anthropic/uuid-2", "ashby", "anthropic"),
        ("https://jobs.smartrecruiters.com/Visa/123", "smartrecruiters", "Visa"),
        ("https://acme.recruitee.com/o/ml-engineer", "recruitee", "acme"),
        ("https://apply.workable.com/derq/j/1234/", "workable", "derq"),
        ("https://neural.pinpointhq.com/en/postings/abc", "pinpoint", "neural"),
        ("https://vision.breezy.hr/p/abc", "breezy", "vision"),
        ("https://scaleup.bamboohr.com/careers/42", "bamboohr", "scaleup"),
        ("https://deepai.jobs.personio.de/job/999", "personio", "deepai"),
        ("https://ats.rippling.com/fastai/jobs/uuid-1", "rippling", "fastai"),
        ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/1", "workday_cxs", "nvidia:wd5:NVIDIAExternalCareerSite"),
        ("https://wd1.myworkdaysite.com/recruiting/snapchat/snap/job/1", "workday_cxs", "snapchat:wd1:snap"),
    ]
    for url, expected_plat, expected_slug in cases:
        info = extract_ats_board_from_url(url)
        assert info is not None, f"Failed to recognize {url}"
        assert info["platform"] == expected_plat
        assert info["slug"] == expected_slug


@pytest.mark.asyncio
async def test_native_board_harvester_extracts_probes_and_filters_dead_boards(monkeypatch, tmp_path):
    monkeypatch.setattr("src.ingestors.board_harvester._collect_existing_board_keys", lambda conn=None: {("greenhouse", "stripe")})
    persisted = []
    monkeypatch.setattr(
        "src.ingestors.board_harvester._persist_verified_board",
        lambda cand, conn=None: persisted.append(cand) or True,
    )

    csv_file = tmp_path / "seed.csv"
    csv_file.write_text(
        "company,url\n"
        "Stripe,https://boards.greenhouse.io/stripe/jobs/1\n"
        "LiveWorkable,https://apply.workable.com/liveworkable/j/AAA/\n"
        "DeadAshby,https://jobs.ashbyhq.com/deadashby/123\n"
        "LiveRippling,https://ats.rippling.com/liverippling/jobs/u1\n",
        encoding="utf-8",
    )

    cands = extract_candidates_from_csv(str(csv_file))
    assert len(cands) == 4

    text_cands = extract_candidates_from_text('[{"company":"PinCo","url":"https://pinco.pinpointhq.com/en/postings/1"}]')
    assert len(text_cands) == 1 and text_cands[0]["company"] == "PinCo"

    with respx.mock:
        respx.get("https://apply.workable.com/api/v1/widget/accounts/liveworkable").mock(
            return_value=httpx.Response(200, json={"jobs": [{"shortcode": "AAA"}, {"shortcode": "BBB"}]})
        )
        respx.get("https://api.ashbyhq.com/posting-api/job-board/deadashby").mock(
            return_value=httpx.Response(404)
        )
        respx.get("https://ats.rippling.com/api/v1/board/liverippling/jobs").mock(
            return_value=httpx.Response(200, json=[{"uuid": "u1"}])
        )
        rep = await harvest_ats_boards(seed_urls=[], csv_path=str(csv_file), max_candidates=20)

    assert rep["discovered_raw"] == 4
    assert rep["new_candidates"] == 3  # Stripe skipped because already configured!
    assert rep["verified_live"] == 2  # DeadAshby rejected on 404!
    assert rep["added"] == 2
    assert {p["platform"] for p in persisted} == {"workable", "rippling"}


# ==============================================================================
# 3. Native Structural & Outcome Ghost-Job / Posting-Reality Engine
# ==============================================================================
def test_native_ghost_detector_invariants_and_board_crosscheck():
    assert title_present_on_board("Senior ML Engineer", ["Senior Machine Learning Engineer", "ML Engineer, Senior"]) is True
    assert title_present_on_board("Rust Kernel Engineer", ["Account Executive", "Frontend React Developer", "HRBP"]) is False

    # 1 structural signal alone -> 'none' (prevents accusing honest employers on one weak heuristic!)
    single_struct = classify_ghost_evidence(age_days=70, repost_count=2, ats_cross_check="no_coverage")
    assert single_struct["reality"] == "likely-evergreen"
    assert single_struct["level"] == "none"

    # 2 structural signals (evergreen + ats_absent) -> 'possible', NEVER 'likely' without outcome!
    two_struct = classify_ghost_evidence(age_days=70, repost_count=3, ats_cross_check="absent")
    assert two_struct["level"] == "possible"
    assert set(two_struct["criteria"]) == {"evergreen_repost", "ats_absent"}

    # Outcome (silent >= 21d) + structural -> 'likely'!
    likely = classify_ghost_evidence(age_days=70, repost_count=2, ats_cross_check="absent", silent_applied_days=28)
    assert likely["level"] == "likely"

    # Closed job ALWAYS yields 'none'
    assert classify_ghost_evidence(age_days=90, repost_count=5, ats_cross_check="absent", silent_applied_days=40, is_closed=True)["level"] == "none"

    # DB-backed cross-check with >= 3 direct ATS jobs fires 'ats_absent' + 'evergreen_repost' -> 'possible'
    old_ts = datetime.now(UTC) - timedelta(days=75)

    class FakeCur:
        def __init__(self):
            self._step = 0

        def execute(self, sql, params=None):
            if "MIN(discovered_at)" in sql:
                self._step = 1
            elif "LOWER(source_ats) = ANY" in sql:
                self._step = 2
            elif "recruiter_reply_emails" in sql:
                self._step = 3

        def fetchone(self):
            if self._step == 1:
                return {"cnt": 3, "first_seen": old_ts}
            return {"oldest_applied": None}

        def fetchall(self):
            if self._step == 2:
                return [
                    {"title": "Account Executive"},
                    {"title": "Sales Operations Lead"},
                    {"title": "Product Designer"},
                ]
            return []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCur()

    res = evaluate_job_ghost_signal(
        {"company": "Acme", "title": "ML Engineer", "source_ats": "linkedin", "canonical_title": "ml engineer"},
        conn=FakeConn(),
    )
    assert res["level"] == "possible"
    assert "ats_absent" in res["criteria"]
    assert "evergreen_repost" in res["criteria"]


# ==============================================================================
# 4. Deterministic CV Fact-Grounding
# ==============================================================================
def test_deterministic_cv_grounding_catches_fabricated_numbers_leaks_and_duplicates():
    profile = {
        "core_skills": ["Python", "PyTorch", "FastAPI", "Docker", "SQL", "TensorRT"],
        "experience_summary": "ML Engineer with 3+ years building Python, PyTorch, and FastAPI systems.",
        "experience": [
            {
                "company": "AlphaAI",
                "role": "ML Engineer",
                "dates": "2024 - Present",
                "bullets": [
                    "Built PyTorch OCR achieving 95% accuracy on KYC documents.",
                    "Deployed TensorRT models at 15 FPS using FastAPI and Docker on AWS EC2.",
                ],
            },
            {
                "company": "BetaCorp",
                "role": "Backend Engineer",
                "dates": "2022 - 2024",
                "bullets": [
                    "Engineered SQL pipelines processing 1,000 events per second.",
                ],
            },
        ],
    }

    good_nums = extract_ungrounded_numbers(
        profile,
        [
            "Built YOLOv8 INT8 inference on AWS EC2 with GPT-4o achieving 95% accuracy at 15 FPS over 1000 events."
        ],
    )
    assert good_nums == []

    bad_nums = extract_ungrounded_numbers(
        profile,
        ["Reduced cloud cost by 65% while leading 12 engineers."],
    )
    assert "65" in bad_nums
    assert "12" in bad_nums

    sovereign_nums = extract_ungrounded_numbers(
        profile,
        ["Reduced cloud cost by 65%."],
        custom_instruction="Mention 65% cloud cost reduction from Q3 project",
    )
    assert sovereign_nums == []

    bad_draft = {
        "tailored_summary": "ML Engineer with 3+ years building Python, PyTorch, FastAPI, Docker, SQL, and TensorRT systems.",
        "skill_categories": [
            {"category": "Core", "skills": ["Python", "PyTorch", "FastAPI", "Docker", "SQL", "TensorRT"]}
        ],
        "tailored_bullets_by_role": [
            [
                "Built PyTorch OCR at BetaCorp achieving 95% accuracy and cutting cost by 65%.",
                "Deployed TensorRT models at 15 FPS using FastAPI and Docker services.",
                "Deployed TensorRT models at 15 FPS using FastAPI and Docker microservices.",
            ],
            [
                "Engineered SQL pipelines processing 1,000 events per second.",
            ],
        ],
    }
    pres = check_preservation(profile, "Python PyTorch FastAPI Docker SQL TensorRT", bad_draft)
    assert pres["passed"] is False
    assert "65" in pres["ungrounded_numbers"]
    assert "AlphaAI -> BetaCorp" in pres["cross_employer_leaks"]
    assert "AlphaAI" in pres["duplicate_bullet_roles"]

    dups = find_duplicate_bullets([
        "Built metadata extraction service for OCR pipeline with Python.",
        "Deployed TensorRT inference engine at 15 FPS on edge GPU.",
    ])
    assert dups == []


# ==============================================================================
# 5. Post-Apply Gmail Recruiter Reply Tracking
# ==============================================================================
def test_recruiter_reply_classification_matching_and_monotonicity():
    assert (
        classify_recruiter_reply(
            "Update on your AI Engineer interview",
            "Thank you for interviewing with our team. Unfortunately, we have decided not to move forward at this time.",
        )
        == "REJECTED"
    )
    assert (
        classify_recruiter_reply(
            "Interview invitation: ML Engineer at Stripe",
            "We would love to invite you to interview with our hiring manager. Pick a time via calendly.com/stripe-hr",
        )
        == "INTERVIEW"
    )
    assert (
        classify_recruiter_reply(
            "Next step: Technical Assessment",
            "Please complete this HackerRank coding challenge within 5 days.",
        )
        == "ASSESSMENT"
    )
    assert (
        classify_recruiter_reply(
            "Offer of Employment - Senior AI Engineer",
            "We are pleased to offer you the position of Senior AI Engineer!",
        )
        == "OFFER"
    )
    assert (
        classify_recruiter_reply(
            "Thanks for applying to Derq",
            "We have received your application and our team will review it shortly.",
        )
        == "ACK"
    )
    assert classify_recruiter_reply("50% off cloud hosting!", "Upgrade your server plan today.") is None

    applied = [
        {"id": 10, "company": "Workable", "title": "Backend Engineer", "outcome_status": "PENDING"},
        {"id": 11, "company": "Derq", "title": "Computer Vision Engineer", "outcome_status": "PENDING"},
        {"id": 12, "company": "Stripe Inc.", "title": "ML Engineer", "outcome_status": "PENDING"},
    ]
    matched_derq = match_reply_to_job(
        sender="Workable <noreply@workablemail.com>",
        subject="Interview invitation for Computer Vision Engineer at Derq",
        body_text="Derq would like to invite you to interview.",
        applied_jobs=applied,
    )
    assert matched_derq is not None and matched_derq["id"] == 11

    matched_stripe = match_reply_to_job(
        sender="Jane Recruiter <jane@stripe.com>",
        subject="Next steps for ML Engineer",
        body_text="Let's schedule a hiring manager chat!",
        applied_jobs=applied,
    )
    assert matched_stripe is not None and matched_stripe["id"] == 12

    assert (
        match_reply_to_job(
            sender="LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>",
            subject="30+ new ML Engineer jobs at Stripe",
            body_text="Apply now at Stripe",
            applied_jobs=applied,
        )
        is None
    )

    assert should_advance_outcome("PENDING", "CALLBACK") is True
    assert should_advance_outcome("CALLBACK", "INTERVIEW") is True
    assert should_advance_outcome("INTERVIEW", "CALLBACK") is False
    assert should_advance_outcome("INTERVIEW", "REJECTED") is True
    assert should_advance_outcome("OFFER", "REJECTED") is False


def test_apply_recruiter_reply_to_db_is_idempotent():
    seen_ids: set[str] = set()
    updates = []
    outcomes = []

    class FakeCur:
        def __init__(self):
            self._last = None

        def execute(self, sql, params=None):
            if "INSERT INTO recruiter_reply_emails" in sql:
                mid = params[0]
                if mid in seen_ids:
                    self._last = None
                else:
                    seen_ids.add(mid)
                    self._last = {"message_id": mid}
            elif "UPDATE jobs" in sql:
                updates.append(params)
            elif "INSERT INTO outcome_events" in sql:
                outcomes.append(params)

        def fetchone(self):
            return self._last

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    class FakeConn:
        def cursor(self):
            return FakeCur()

        def commit(self):
            pass

    conn = FakeConn()
    job = {"id": 42, "company": "Derq", "title": "ML Engineer", "outcome_status": "PENDING", "workflow_stage": "APPLIED"}

    adv1, out1 = apply_recruiter_reply_to_db(
        conn, "<msg-1@derq.com>", job, "INTERVIEW", "hr@derq.com", "Interview invite"
    )
    assert adv1 is True and out1 == "INTERVIEW"
    assert len(updates) == 1 and len(outcomes) == 1

    adv2, out2 = apply_recruiter_reply_to_db(
        conn, "<msg-1@derq.com>", job, "INTERVIEW", "hr@derq.com", "Interview invite"
    )
    assert adv2 is False and out2 is None
    assert len(updates) == 1 and len(outcomes) == 1


# ==============================================================================
# 6. ATS FetchNew Incremental Hydration & Soft-Close Safety Invariants
# ==============================================================================
@pytest.mark.asyncio
async def test_workday_fetchnew_skips_detail_http_call_for_existing_jobs(monkeypatch):
    monkeypatch.setattr("src.ingestors.ats_poller._workday_search_terms", lambda: ["Machine Learning"])
    monkeypatch.setattr(
        "src.ingestors.ats_poller.touch_existing_external_job",
        lambda conn, src, ext_id: ext_id == "/job/ML-Remote/R100",
    )

    cfg = {
        "company": "Snap",
        "tenant": "snapchat",
        "wd_instance": "wd1",
        "site": "snap",
        "shared_site_host": True,
    }
    with respx.mock:
        respx.post("https://wd1.myworkdaysite.com/wday/cxs/snapchat/snap/jobs").mock(
            return_value=httpx.Response(
                200,
                json={
                    "total": 1,
                    "jobPostings": [
                        {
                            "title": "Machine Learning Engineer",
                            "locationsText": "Remote, Worldwide",
                            "externalPath": "/job/ML-Remote/R100",
                        }
                    ],
                },
            )
        )
        detail_route = respx.get(
            "https://wd1.myworkdaysite.com/wday/cxs/snapchat/snap/job/ML-Remote/R100"
        ).mock(return_value=httpx.Response(500))
        async with httpx.AsyncClient() as client:
            added = await poll_workday(client, None, cfg, max_pages=1)

    assert added == 0
    assert detail_route.called is False


@pytest.mark.asyncio
async def test_greenhouse_records_all_seen_ids_for_soft_close_and_empty_is_noop(monkeypatch):
    monkeypatch.setattr("src.ingestors.ats_poller._get_board_health", lambda *a, **k: None)
    monkeypatch.setattr("src.ingestors.ats_poller._record_board_health", lambda *a, **k: None)
    monkeypatch.setattr("src.ingestors.ats_poller.insert_job", lambda *a, **k: False)

    closed_calls = []
    monkeypatch.setattr(
        "src.ingestors.ats_poller.mark_unseen_board_jobs_closed",
        lambda conn, plat, comp, ids: closed_calls.append((plat, comp, list(ids))) or 0,
    )

    with respx.mock:
        respx.get("https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=true").mock(
            return_value=httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 111,
                            "title": "Old Open Role",
                            "updated_at": "2020-01-01T00:00:00Z",
                            "location": {"name": "Remote"},
                            "content": "old",
                        },
                        {
                            "id": 222,
                            "title": "AI Engineer",
                            "updated_at": datetime.now(UTC).isoformat(),
                            "location": {"name": "Remote"},
                            "content": "fresh",
                        },
                    ]
                },
            )
        )
        async with httpx.AsyncClient() as client:
            await poll_greenhouse(client, None, "stripe")

    assert len(closed_calls) == 1
    assert closed_calls[0][0] == "greenhouse" and closed_calls[0][1] == "Stripe"
    assert set(closed_calls[0][2]) == {"111", "222"}
    assert mark_unseen_board_jobs_closed(object(), "greenhouse", "Stripe", []) == 0


# ==============================================================================
# 7. Multilingual Sensitive, Identity & Residency Field Park Guard
# ==============================================================================
def test_sensitive_identity_and_residency_field_classification():
    assert classify_guarded_field({"label": "Qual é o seu CPF?"})[0] == "identity"
    assert classify_guarded_field({"label": "Aadhaar Number"})[0] == "identity"
    assert classify_guarded_field({"label": "PAN Card Number"})[0] == "identity"
    assert classify_guarded_field({"label": "Social Security Number (SSN)"})[0] == "identity"
    assert classify_guarded_field({"label": "Current State of Residence"})[0] == "residency"
    assert classify_guarded_field({"label": "Pretensão salarial"})[0] == "sensitive"
    assert classify_guarded_field({"label": "Authorization to work in the United States"})[0] == "sensitive"

    assert classify_guarded_field({"label": "Current Organization"})[0] is None
    assert classify_guarded_field({"label": "First Name"})[0] is None


@pytest.mark.asyncio
async def test_llm_planner_never_sends_or_accepts_guarded_fields(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        "src.apply.llm_form_agent.resolve_chat_endpoint",
        lambda p, m: ("https://api.openai.com/v1/chat/completions", "sk-test", "gpt-4o"),
    )

    sent_payloads = []

    def _llm_handler(request):
        body = json.loads(request.content)
        sent_payloads.append(json.loads(body["messages"][1]["content"]))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({
                                "field_0": "Ada Lovelace",
                                "field_1": "123.456.789-00",
                                "field_2": "California",
                            })
                        }
                    }
                ]
            },
        )

    schema = [
        {"field_id": "field_0", "tag": "input", "type": "text", "label": "Full Name", "required": True},
        {"field_id": "field_1", "tag": "input", "type": "text", "label": "CPF / Tax ID", "required": True},
        {
            "field_id": "field_2",
            "tag": "select",
            "type": "select",
            "label": "Current State of Residence",
            "required": True,
            "options": [{"value": "", "text": "Select"}, {"value": "CA", "text": "California"}],
        },
    ]
    profile = {"name": "Ada Lovelace", "email": "ada@example.com", "location": "Hyderabad, India"}

    with respx.mock:
        respx.post("https://api.openai.com/v1/chat/completions").mock(side_effect=_llm_handler)
        plan = await plan_form_fill_with_llm(schema, {"company": "Acme", "title": "MLE"}, profile)

    sent_field_ids = [f["field_id"] for f in sent_payloads[0]["form_fields"]]
    assert sent_field_ids == ["field_0"]
    assert "field_1" not in plan and "field_2" not in plan

    parked = find_parked_guarded_fields(schema, plan)
    assert {p["field_id"] for p in parked} == {"field_1", "field_2"}
    assert {p["category"] for p in parked} == {"identity", "residency"}


@pytest.mark.asyncio
async def test_prepare_escalates_to_human_gate_on_required_sensitive_or_residency_field(monkeypatch, tmp_path):
    html_file = tmp_path / "guarded_form.html"
    html_file.write_text(
        """
        <html><body>
          <main>
            <form>
              <label for="first_name">First Name*</label>
              <input id="first_name" name="first_name" type="text" required />
              <label for="email">Email*</label>
              <input id="email" name="email" type="email" required />
              <label for="state_res">Current State of Residence*</label>
              <select id="state_res" name="state_of_residence" required>
                <option value="">-- Select --</option>
                <option value="AL">Alabama</option>
                <option value="CA">California</option>
              </select>
              <label for="ssn">Tax ID / SSN*</label>
              <input id="ssn" name="ssn" type="text" required />
              <input id="resume" name="resume" type="file" />
              <button type="submit">Submit Application</button>
            </form>
          </main>
        </body></html>
        """,
        encoding="utf-8",
    )
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(b"%PDF-1.4 test")
    url = f"file://{html_file.resolve()}"

    profile = {
        "name": "Ada Lovelace",
        "email": "ada@example.com",
        "location": "Hyderabad, India",
        "application_defaults": {"first_name": "Ada"},
    }
    monkeypatch.setattr("src.apply.runner.get_master_profile", lambda: profile)

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page()
        await page.goto(url)
        filled, parked = await smart_fill_form_with_report(
            page,
            {"id": 1, "company": "Garner", "title": "MLE", "tailored_pdf_path": str(pdf)},
            profile,
        )
        assert filled["first_name"] == "Ada"
        assert filled["email"] == "ada@example.com"
        assert await page.input_value("#ssn") == ""
        assert await page.input_value("#state_res") == ""
        assert len(parked) == 2
        await browser.close()

    res = await _run_prepare_browser_steps(
        {"id": 999, "company": "Garner", "title": "MLE", "apply_url": url, "tailored_pdf_path": str(pdf)},
        evidence_dir=tmp_path,
        headless=True,
    )
    assert res["status"] == "ESCALATED"
    assert res["router_path"] == "HUMAN_GATE"
    assert res["feasible"] is False
    assert res["human_gate"] is True
    assert len(res["parked_fields"]) == 2
