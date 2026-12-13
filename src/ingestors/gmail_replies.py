"""Post-Apply Recruiter Reply Tracker via Gmail IMAP.

Key mail-matching invariants:
- Never matches on ATS relay domains (greenhouse-mail.io, ashbyhq.com, lever.co, etc.)
- Strips ATS pseudo display names ('Workable', 'Greenhouse', 'Ashby', ...) so a relay brand
  never steals mail belonging to another employer named in the Subject
- Classifies replies deterministically (OFFER > REJECTED > INTERVIEW > ASSESSMENT > ACK)
  so post-interview rejections ('Thanks for interviewing, unfortunately...') classify as REJECTED
- Advances job outcome_status / workflow_stage monotonically and idempotently via
  recruiter_reply_emails ledger + outcome_events
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import email
from email.header import decode_header
import email.policy
import email.utils
import hashlib
import imaplib
import logging
import os
import re
from typing import Any

from bs4 import BeautifulSoup

from src.config import load_config
from src.db import get_connection
from src.notify import alert

logger = logging.getLogger(__name__)

# ATS relay domains: never attribute mail to the ATS company itself based on sender domain!
ATS_RELAY_DOMAINS: frozenset[str] = frozenset({
    "greenhouse-mail.io",
    "greenhouse.io",
    "ashbyhq.com",
    "lever.co",
    "hire.lever.co",
    "workablemail.com",
    "workable.com",
    "smartrecruiters.com",
    "myworkday.com",
    "myworkdayjobs.com",
    "icims.com",
    "bamboohr.com",
    "recruitee.com",
    "teamtailor.com",
    "breezy.hr",
    "jobvite.com",
    "jazzhr.com",
    "personio.de",
    "pinpointhq.com",
    "dover.com",
    "rippling.com",
    "gem.com",
    "wellfound.com",
    "instahyre.com",
    "naukri.com",
    "linkedin.com",
    "indeed.com",
    "gmail.com",
    "googlemail.com",
    "outlook.com",
    "hotmail.com",
    "yahoo.com",
    "icloud.com",
    "proton.me",
    "protonmail.com",
})

# Sender display names that represent relays/generic mailboxes rather than the hiring employer
ATS_PSEUDO_NAMES: frozenset[str] = frozenset({
    "greenhouse",
    "lever",
    "ashby",
    "workable",
    "workday",
    "smartrecruiters",
    "icims",
    "bamboohr",
    "recruitee",
    "teamtailor",
    "breezy",
    "jobvite",
    "jazzhr",
    "no-reply",
    "noreply",
    "donotreply",
    "do-not-reply",
    "careers",
    "recruiting",
    "recruitment",
    "talent",
    "talent acquisition",
    "hiring",
    "hiring team",
    "hr",
    "jobs",
    "notifications",
    "team",
    "support",
})

# Bulk job-alert / newsletter sender patterns to exclude from reply tracking
JOB_ALERT_SENDER_PATTERNS: tuple[str, ...] = (
    "jobalerts-noreply@linkedin.com",
    "jobs-listings@linkedin.com",
    "jobs-noreply@linkedin.com",
    "alert@indeed.com",
    "jobalert@",
    "job-alerts@",
    "alerts@naukri.com",
    "noreply@glassdoor.com",
    "remotive.com",
    "arbeitnow.com",
    "himalayas.app",
    "newsletter@",
    "digest@",
)

_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:inc\.?|llc\.?|ltd\.?|limited|corp\.?|corporation|pvt\.?|private|llp|gmbh|plc|s\.a\.|b\.v\.)\s*$",
    re.IGNORECASE,
)

# Priority-ordered reply classification patterns
_OFFER_PATTERNS: tuple[str, ...] = (
    r"\bpleased to offer\b",
    r"\bdelighted to offer\b",
    r"\bexcited to offer\b",
    r"\bformal offer\b",
    r"\boffer letter\b",
    r"\bextend(?:ing)? an offer\b",
    r"\boffer of employment\b",
)

_REJECTED_PATTERNS: tuple[str, ...] = (
    r"\bunfortunately\b",
    r"\bnot moving forward\b",
    r"\bnot be moving forward\b",
    r"\bdecided not to move forward\b",
    r"\bmove forward with other\b",
    r"\bproceed(?:ing)? with other\b",
    r"\bpursue other candidates\b",
    r"\bdecided not to proceed\b",
    r"\bwill not be proceeding\b",
    r"\bregret to inform\b",
    r"\bposition has been filled\b",
    r"\bnot a match at this time\b",
    r"\bunable to offer you\b",
    r"\bwe have chosen to move forward with\b",
)

_INTERVIEW_PATTERNS: tuple[str, ...] = (
    r"\binvite you to (?:an? )?interview\b",
    r"\binterview invitation\b",
    r"\binterview invite\b",
    r"\bschedule an? (?:interview|call|chat|screen)\b",
    r"\bschedule your (?:interview|call|screen)\b",
    r"\btechnical (?:interview|screen)\b",
    r"\bphone screen\b",
    r"\bcoding interview\b",
    r"\bhiring manager (?:screen|chat|interview|call)\b",
    r"\bavailability for an? (?:interview|call|chat)\b",
    r"\bnext steps? in the interview\b",
    r"\blove to (?:chat|speak|connect) with you about\b",
    r"calendly\.com/",
    r"goodtime\.io/",
    r"ashbyhq\.com/scheduling",
)

_ASSESSMENT_PATTERNS: tuple[str, ...] = (
    r"\bcoding challenge\b",
    r"\bonline assessment\b",
    r"\btechnical assessment\b",
    r"\btake[- ]home (?:assignment|project|challenge|test)\b",
    r"\bhackerrank\b",
    r"\bcodesignal\b",
    r"\bcodility\b",
    r"\bcoderpad\b",
)

_ACK_PATTERNS: tuple[str, ...] = (
    r"\bthank you for applying\b",
    r"\bthanks for applying\b",
    r"\bwe(?:'ve| have) received your application\b",
    r"\bapplication has been received\b",
    r"\bapplication was received\b",
    r"\bconfirming receipt of your application\b",
    r"\bthanks for your interest in\b",
)

_HIRING_CONTEXT_RE = re.compile(
    r"\b(?:application|applied|interview|candidate|position|role|opportunity|recruiting|hiring|assessment|offer)\b",
    re.IGNORECASE,
)

# Monotonic advancement rank (prevents downgrading INTERVIEW back to CALLBACK/ACK)
OUTCOME_RANK: dict[str, int] = {
    "PENDING": 0,
    "ACK": 0,
    "CALLBACK": 1,
    "INTERVIEW": 2,
    "OFFER": 3,
}


def _decode_header_str(val: str) -> str:
    if not val:
        return ""
    parts = []
    for part, enc in decode_header(val):
        if isinstance(part, bytes):
            parts.append(part.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(str(part))
    return " ".join(parts).strip()


def normalize_company_for_match(company: str) -> str:
    """Strips legal entity suffixes and punctuation for reliable employer matching."""
    text = (company or "").strip().lower()
    text = re.sub(r"[^a-z0-9\s.&+-]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    prev = None
    while prev != text:
        prev = text
        text = _LEGAL_SUFFIX_RE.sub("", text).strip(" ,.-")
    return text


def _is_relay_domain(domain: str) -> bool:
    dom = (domain or "").strip().lower().lstrip("@")
    if not dom:
        return True
    return any(dom == r or dom.endswith("." + r) for r in ATS_RELAY_DOMAINS)


def _is_pseudo_display_name(display_name: str) -> bool:
    clean = re.sub(r"[^a-z0-9\s-]", " ", (display_name or "").lower()).strip()
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        return True
    if clean in ATS_PSEUDO_NAMES:
        return True
    # Also ignore bare relay mentions like "Workable Recruiting" or "Greenhouse Notifications"
    tokens = clean.split()
    return all(t in ATS_PSEUDO_NAMES for t in tokens)


def _is_job_alert_sender(sender: str) -> bool:
    low = (sender or "").lower()
    return any(pat in low for pat in JOB_ALERT_SENDER_PATTERNS)


def _whole_word_match(text: str, needle: str) -> bool:
    if not text or len(needle) < 2:
        return False
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])", text, re.IGNORECASE))


def classify_recruiter_reply(subject: str, body_text: str) -> str | None:
    """Deterministically classifies an inbound employer email into OFFER, REJECTED, INTERVIEW, ASSESSMENT, or ACK."""
    subj = (subject or "").strip()
    body = (body_text or "").strip()[:3000]
    combined = f"{subj}\n{body}"

    if not _HIRING_CONTEXT_RE.search(combined):
        # Allow unambiguous scheduling/offer/assessment markers even without generic keywords
        if not any(re.search(p, combined, re.IGNORECASE) for p in (*_OFFER_PATTERNS, *_ASSESSMENT_PATTERNS)):
            return None

    # 1. Offer (highest positive milestone)
    if any(re.search(p, combined, re.IGNORECASE) for p in _OFFER_PATTERNS):
        return "OFFER"

    # 2. Rejection MUST run before INTERVIEW so post-interview rejections classify accurately!
    if any(re.search(p, combined, re.IGNORECASE) for p in _REJECTED_PATTERNS):
        return "REJECTED"

    # 3. Interview invitation / scheduling
    if any(re.search(p, combined, re.IGNORECASE) for p in _INTERVIEW_PATTERNS):
        return "INTERVIEW"

    # 4. Technical assessment / coding challenge
    if any(re.search(p, combined, re.IGNORECASE) for p in _ASSESSMENT_PATTERNS):
        return "ASSESSMENT"

    # 5. Standard application receipt acknowledgement
    if any(re.search(p, combined, re.IGNORECASE) for p in _ACK_PATTERNS):
        return "ACK"

    return None


def match_reply_to_job(
    sender: str,
    subject: str,
    body_text: str,
    applied_jobs: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Matches an inbound recruiter reply to the best applied job without ATS relay false positives."""
    if not applied_jobs or _is_job_alert_sender(sender):
        return None

    display_name, addr = email.utils.parseaddr(sender or "")
    domain = addr.split("@", 1)[1].lower().strip() if "@" in addr else ""
    domain_root = domain.split(".")[0] if domain and not _is_relay_domain(domain) else ""
    usable_display = "" if _is_pseudo_display_name(display_name) else display_name.lower()
    subj_low = (subject or "").lower()
    body_head = (body_text or "")[:800].lower()

    best_job: dict[str, Any] | None = None
    best_score = 0

    for job in applied_jobs:
        comp_raw = str(job.get("company") or "").strip()
        comp_norm = normalize_company_for_match(comp_raw)
        if len(comp_norm) < 2:
            continue
        comp_compact = re.sub(r"[^a-z0-9]", "", comp_norm)

        score = 0
        # 1. Subject mention (most reliable across both direct & ATS-relayed mail)
        if _whole_word_match(subj_low, comp_norm):
            score += 50
        # 2. Non-pseudo sender display name
        if usable_display and _whole_word_match(usable_display, comp_norm):
            score += 45
        # 3. Non-relay sender domain matches employer slug (e.g. jane@stripe.com -> Stripe)
        if domain_root and len(comp_compact) >= 3 and (domain_root == comp_compact or comp_compact in domain_root):
            score += 40
        # 4. Opening body mention (only as corroboration or when subject has hiring phrasing)
        if _whole_word_match(body_head, comp_norm):
            if score > 0 or _HIRING_CONTEXT_RE.search(subj_low):
                score += 20

        if score == 0:
            continue

        # Disambiguate multiple applications at the same company via role title overlap
        title_tokens = {
            w
            for w in re.findall(r"[a-z0-9+#]{3,}", str(job.get("title") or "").lower())
            if w not in {"senior", "junior", "engineer", "developer", "remote", "role", "the", "and"}
        }
        if title_tokens:
            hits = sum(1 for tok in title_tokens if _whole_word_match(f"{subj_low} {body_head}", tok))
            score += min(15, hits * 5)

        if score > best_score:
            best_score = score
            best_job = job

    return best_job if best_score >= 20 else None


def map_classification_to_outcome(classification: str) -> str | None:
    """Maps reply classification into Relentless outcome_status vocabulary."""
    c = (classification or "").strip().upper()
    if c == "OFFER":
        return "OFFER"
    if c == "INTERVIEW":
        return "INTERVIEW"
    if c == "ASSESSMENT":
        return "CALLBACK"
    if c == "REJECTED":
        return "REJECTED"
    return None  # ACK does not change outcome_status


def should_advance_outcome(current_outcome: str | None, new_outcome: str | None) -> bool:
    """Monotonic outcome advancement: never downgrades INTERVIEW -> CALLBACK or OFFER -> REJECTED."""
    if not new_outcome:
        return False
    cur = (current_outcome or "PENDING").strip().upper()
    nxt = new_outcome.strip().upper()
    if cur == nxt:
        return False
    if cur == "OFFER":
        return False
    if nxt == "REJECTED":
        return True
    cur_rank = OUTCOME_RANK.get(cur, 0)
    nxt_rank = OUTCOME_RANK.get(nxt, 0)
    return nxt_rank > cur_rank


def _is_reply_processed(message_id: str, conn=None) -> bool:
    if not message_id:
        return False

    def _q(c) -> bool:
        with c.cursor() as cur:
            try:
                cur.execute("SELECT 1 FROM recruiter_reply_emails WHERE message_id = %s;", (message_id,))
                return cur.fetchone() is not None
            except Exception:
                if hasattr(c, "rollback"):
                    c.rollback()
                return False

    if conn is not None:
        return _q(conn)
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("RELENTLESS_TEST_LIVE_DB"):
        return False
    try:
        with get_connection() as c:
            return _q(c)
    except Exception:
        return False


def _load_applied_jobs(conn=None) -> list[dict[str, Any]]:
    def _q(c) -> list[dict[str, Any]]:
        with c.cursor() as cur:
            cur.execute(
                """
                SELECT id, company, title, outcome_status, workflow_stage, human_action_at
                FROM jobs
                WHERE human_action = 'APPLIED'
                   OR workflow_stage IN ('APPLIED', 'CALLBACK', 'SUBMITTING', 'READY_FOR_REVIEW')
                ORDER BY COALESCE(human_action_at, discovered_at) DESC
                LIMIT 250;
                """
            )
            return [dict(r) for r in cur.fetchall()]

    if conn is not None:
        return _q(conn)
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("RELENTLESS_TEST_LIVE_DB"):
        return []
    try:
        with get_connection() as c:
            return _q(c)
    except Exception as e:
        logger.debug("Could not load applied jobs for reply matching: %s", e)
        return []


def apply_recruiter_reply_to_db(
    conn,
    message_id: str,
    job: dict[str, Any],
    classification: str,
    sender: str,
    subject: str,
    received_at: datetime | None = None,
) -> tuple[bool, str | None]:
    """Idempotently records a matched recruiter reply and monotonically advances outcome_status.

    Returns (advanced_and_should_notify, mapped_outcome).
    """
    mapped_outcome = map_classification_to_outcome(classification)

    def _exec(c) -> tuple[bool, str | None]:
        with c.cursor() as cur:
            try:
                cur.execute(
                    """
                    INSERT INTO recruiter_reply_emails (
                        message_id, job_id, company, sender, subject, classification, received_at, processed_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (message_id) DO NOTHING
                    RETURNING message_id;
                    """,
                    (
                        message_id,
                        job["id"],
                        job.get("company"),
                        sender[:256],
                        subject[:500],
                        classification,
                        received_at or datetime.now(UTC),
                    ),
                )
                inserted = cur.fetchone() is not None
            except Exception as e:
                if hasattr(c, "rollback"):
                    c.rollback()
                logger.debug("recruiter_reply_emails insert skipped (run migration 0017): %s", e)
                return False, None

            if not inserted:
                c.commit()
                return False, None

            advanced = False
            if mapped_outcome and should_advance_outcome(job.get("outcome_status"), mapped_outcome):
                next_stage = "CALLBACK" if mapped_outcome in ("CALLBACK", "INTERVIEW", "OFFER") else job.get("workflow_stage")
                cur.execute(
                    """
                    UPDATE jobs
                    SET outcome_status = %s,
                        workflow_stage = COALESCE(%s, workflow_stage)
                    WHERE id = %s;
                    """,
                    (mapped_outcome, next_stage, job["id"]),
                )
                note = f"[{classification}] {subject[:180]}"
                cur.execute(
                    """
                    INSERT INTO outcome_events (job_id, kind, occurred_at, source, notes)
                    VALUES (%s, %s, %s, 'gmail_reply', %s);
                    """,
                    (job["id"], mapped_outcome, received_at or datetime.now(UTC), note),
                )
                advanced = True

            c.commit()
            return advanced, mapped_outcome

    if conn is not None:
        return _exec(conn)
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("RELENTLESS_TEST_LIVE_DB"):
        return bool(mapped_outcome and should_advance_outcome(job.get("outcome_status"), mapped_outcome)), mapped_outcome
    try:
        with get_connection() as c:
            return _exec(c)
    except Exception as e:
        logger.warning("Failed persisting recruiter reply for job #%s: %s", job.get("id"), e)
        return False, None


def _extract_plain_text(msg: email.message.Message) -> str:
    plain = ""
    html = ""
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain" and not plain:
                payload = part.get_payload(decode=True)
                if payload:
                    plain = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            elif ctype == "text/html" and not html:
                payload = part.get_payload(decode=True)
                if payload:
                    html = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                html = decoded
            else:
                plain = decoded
    if plain.strip():
        return plain.strip()
    if html.strip():
        return BeautifulSoup(html, "html.parser").get_text(separator="\n", strip=True)
    return ""


def fetch_recent_inbox_emails_sync(
    gmail_address: str,
    gmail_password: str,
    lookback_days: int = 7,
    max_messages: int = 120,
) -> list[dict[str, Any]]:
    """Fetches recent unprocessed INBOX emails (excluding bulk job alerts) for recruiter reply matching."""
    cutoff_dt = datetime.now(UTC) - timedelta(days=max(1, int(lookback_days)))
    since_date = cutoff_dt.strftime("%d-%b-%Y")
    results: list[dict[str, Any]] = []

    try:
        mail = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        mail.login(gmail_address, gmail_password)
        status_box, _ = mail.select("INBOX", readonly=True)
        if status_box != "OK":
            mail.logout()
            return []

        status, data = mail.uid("search", None, f'(SINCE "{since_date}")')
        if status != "OK" or not data or not data[0]:
            mail.logout()
            return []

        uids = list(reversed(data[0].split()))[:max_messages]
        candidate_uids: list[tuple[bytes, str, str, str, datetime | None]] = []

        for i in range(0, len(uids), 100):
            chunk = uids[i : i + 100]
            uid_set = b",".join(chunk).decode("ascii")
            st, hdr_data = mail.uid(
                "fetch", uid_set, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID SUBJECT FROM DATE)])"
            )
            if st != "OK" or not hdr_data:
                continue
            for item in hdr_data:
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                hdr_msg = email.message_from_bytes(item[1], policy=email.policy.default)
                subject = _decode_header_str(hdr_msg.get("Subject", ""))
                sender = _decode_header_str(hdr_msg.get("From", ""))
                date_hdr = hdr_msg.get("Date", "")
                msg_id = (hdr_msg.get("Message-ID") or "").strip()
                if not msg_id:
                    msg_id = hashlib.sha256(f"{sender}|{subject}|{date_hdr}".encode()).hexdigest()

                if _is_job_alert_sender(sender):
                    continue
                if _is_reply_processed(msg_id):
                    continue

                received_dt: datetime | None = None
                if date_hdr:
                    try:
                        parsed = email.utils.parsedate_to_datetime(date_hdr)
                        received_dt = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
                    except Exception:
                        received_dt = None

                uid_match = re.search(rb"UID (\d+)", item[0])
                if uid_match:
                    candidate_uids.append((uid_match.group(1), msg_id, subject, sender, received_dt))

        for msg_uid, msg_id, subject, sender, received_dt in candidate_uids:
            st, body_data = mail.uid("fetch", msg_uid, "(BODY.PEEK[])")
            if st != "OK" or not body_data:
                continue
            raw_email = next((p[1] for p in body_data if isinstance(p, tuple) and len(p) > 1), None)
            if not raw_email:
                continue
            msg = email.message_from_bytes(raw_email, policy=email.policy.default)
            body_text = _extract_plain_text(msg)
            results.append({
                "message_id": msg_id,
                "subject": subject,
                "sender": sender,
                "body": body_text,
                "received_at": received_dt,
            })

        try:
            mail.logout()
        except Exception:
            pass
    except Exception as e:
        logger.warning("Recruiter reply IMAP scan failed: %s", e)

    return results


async def poll_recruiter_replies(lookback_days: int | None = None) -> int:
    """Scans recent Gmail INBOX for recruiter replies to applied jobs and updates outcome_status."""
    cfg = load_config()
    if not getattr(cfg.gmail_scanner, "track_recruiter_replies", True):
        return 0

    gmail_address = os.getenv("GMAIL_ADDRESS", "").strip()
    gmail_password = os.getenv("GMAIL_APP_PASSWORD", "").strip()
    if not gmail_address or not gmail_password:
        return 0

    applied_jobs = await asyncio.to_thread(_load_applied_jobs)
    if not applied_jobs:
        return 0

    days = lookback_days if lookback_days is not None else int(getattr(cfg.gmail_scanner, "reply_lookback_days", 7))
    inbox_emails = await asyncio.to_thread(
        fetch_recent_inbox_emails_sync,
        gmail_address=gmail_address,
        gmail_password=gmail_password,
        lookback_days=days,
    )
    if not inbox_emails:
        return 0

    updated_count = 0
    icons = {
        "OFFER": "🏆",
        "INTERVIEW": "🎉",
        "CALLBACK": "📝",
        "REJECTED": "📩",
    }

    for mail in inbox_emails:
        classification = classify_recruiter_reply(mail["subject"], mail["body"])
        if not classification:
            continue
        matched_job = match_reply_to_job(mail["sender"], mail["subject"], mail["body"], applied_jobs)
        if not matched_job:
            continue

        advanced, mapped = await asyncio.to_thread(
            apply_recruiter_reply_to_db,
            None,
            mail["message_id"],
            matched_job,
            classification,
            mail["sender"],
            mail["subject"],
            mail.get("received_at"),
        )
        if advanced and mapped:
            updated_count += 1
            matched_job["outcome_status"] = mapped
            icon = icons.get(mapped, "📬")
            alert(
                f"{icon} Recruiter Reply Detected ({mapped}) — Job #{matched_job['id']} "
                f"({matched_job.get('company')} — {matched_job.get('title')})\n"
                f"Subject: {mail['subject'][:140]}"
            )

    if updated_count > 0:
        logger.info("Recruiter Reply Tracker: updated %d applied job outcome(s) from Gmail.", updated_count)
    return updated_count
