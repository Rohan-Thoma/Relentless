"""Direct Native Public ATS Connectors (Workable, Pinpoint, Breezy, BambooHR, Personio, Rippling, Himalayas).

Every adapter talks directly to the employer's own public ATS endpoint (keyless, zero middlemen),
uses ETag/304 & self-pruning board health backoff, applies FetchNew incremental hydration on
detail-fetch platforms, and performs safe full-board soft-close liveness sweeps.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
import httpx

from src.config import load_config
from src.httpx_utils import get_with_retry
from src.ingestors.common import (
    clean_html,
    insert_job,
    mark_unseen_board_jobs_closed,
    matches_basic_filters,
    touch_existing_external_job,
)
from src.ingestors.freshness import is_timestamp_fresh
from src.ingestors.location_policy import extract_job_location_facts
from src.ingestors.url_resolver import extract_public_hiring_email, register_discovered_board

logger = logging.getLogger(__name__)


def _max_age_hours() -> float:
    cfg = load_config()
    days = getattr(cfg.ingestion, "max_job_age_days", 7)
    return float(days) * 24.0 if days > 0 else 0.0


def _extract_wm(title: str, loc: str, jd: str, is_remote: bool | None = None) -> str:
    return extract_job_location_facts(
        title=title, location=loc, jd_text=jd, is_remote_hint=is_remote
    ).work_mode


async def _insert_async(conn, *args, **kwargs) -> bool:
    if conn is None:
        return await asyncio.to_thread(insert_job, None, *args, **kwargs)
    return insert_job(conn, *args, **kwargs)


def _extract_ld_job_description(raw_html: str) -> str:
    """Extracts schema.org JobPosting description from an ATS detail page's ld+json block."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = (script.string or script.get_text() or "").strip()
        if not raw_json:
            continue
        try:
            data = json.loads(raw_json)
        except Exception as e:
            logger.debug("Skipping invalid ld+json block: %s", e)
            continue
        nodes = data if isinstance(data, list) else [data]
        expanded: list[dict] = []
        for n in nodes:
            if isinstance(n, dict):
                if isinstance(n.get("@graph"), list):
                    expanded.extend(x for x in n["@graph"] if isinstance(x, dict))
                else:
                    expanded.append(n)
        for item in expanded:
            jtype = item.get("@type")
            types = jtype if isinstance(jtype, list) else [jtype]
            if any(str(t).lower() == "jobposting" for t in types if t):
                desc = item.get("description")
                if isinstance(desc, str) and desc.strip():
                    return clean_html(html.unescape(desc))
    return ""


def _title_passes_fast(title: str) -> bool:
    """Fast title-only pre-check to skip detail fetches for non-target roles."""
    prefs = load_config().candidate_preferences
    t_low = (title or "").lower()
    for bad in prefs.exclude_title_keywords:
        if re.search(r"\b" + re.escape(bad.lower()) + r"\b", t_low):
            return False
    tech_tokens = {"c++", "c#", ".net", "node.js", "ai", "ml"}
    for good in prefs.target_role_keywords:
        g = good.lower()
        pat = (
            r"(?:^|[^a-z0-9])" + re.escape(g) + r"(?:$|[^a-z0-9])"
            if g in tech_tokens
            else r"\b" + re.escape(g) + r"\b"
        )
        if re.search(pat, t_low):
            return True
    return False


# ==============================================================================
# 1. Workable (Single-Call Public Widget API with inline descriptions)
# ==============================================================================
async def poll_workable(client: httpx.AsyncClient, conn, board: str) -> int:
    from src.ingestors.ats_poller import _get_board_health, _record_board_health, _should_skip_board

    health = await asyncio.to_thread(_get_board_health, "workable", board)
    if _should_skip_board(health):
        return 0
    headers = {"If-None-Match": health["etag"]} if (health and health.get("etag")) else None

    url = f"https://apply.workable.com/api/v1/widget/accounts/{board}?details=true"
    resp = await get_with_retry(client, url, headers=headers)
    if resp.status_code == 304:
        await asyncio.to_thread(_record_board_health, "workable", board, 304, 0, health.get("etag"))
        return 0
    if resp.status_code != 200:
        await asyncio.to_thread(_record_board_health, "workable", board, resp.status_code, 0)
        return 0

    data = resp.json()
    raw_jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(raw_jobs, list):
        return 0

    # Workable repeats one row per office under the same shortcode; merge locations cleanly
    grouped: dict[str, list[dict]] = {}
    order: list[str] = []
    for row in raw_jobs:
        sc = str(row.get("shortcode") or "").strip()
        if not sc:
            continue
        if sc not in grouped:
            order.append(sc)
            grouped[sc] = []
        grouped[sc].append(row)

    added = 0
    max_hrs = _max_age_hours()
    comp_name = str(data.get("name") or board.capitalize()).strip()

    for sc in order:
        rows = grouped[sc]
        first = rows[0]
        if not is_timestamp_fresh(first.get("published_on"), max_hrs):
            continue
        title = str(first.get("title") or "").strip()
        loc_parts = []
        for r in rows:
            seg = ", ".join(filter(None, [r.get("city") or "", r.get("state") or "", r.get("country") or ""]))
            if seg and seg not in loc_parts:
                loc_parts.append(seg)
        is_rem = any(bool(r.get("telecommuting")) for r in rows)
        if is_rem:
            loc_parts.append("Remote")
        loc = "; ".join(loc_parts) or ("Remote" if is_rem else "")
        jd = clean_html(str(first.get("description") or ""))

        if matches_basic_filters(title, loc, jd_text=jd, is_remote=True if is_rem else None):
            wm = _extract_wm(title, loc, jd, is_remote=True if is_rem else None)
            email_hint = extract_public_hiring_email(jd)
            apply_url = str(first.get("url") or f"https://apply.workable.com/{board}/j/{sc}/")
            if await _insert_async(
                conn,
                "workable",
                comp_name,
                title,
                loc,
                apply_url,
                jd,
                work_mode=wm,
                external_job_id=sc,
                hiring_contact_email=email_hint,
            ):
                added += 1

    if order:
        await asyncio.to_thread(mark_unseen_board_jobs_closed, conn, "workable", comp_name, order)
    await asyncio.to_thread(_record_board_health, "workable", board, 200, added, resp.headers.get("etag"), comp_name)
    return added


# ==============================================================================
# 2. Pinpoint HQ (Single-Call Public Postings JSON API)
# ==============================================================================
async def poll_pinpoint(client: httpx.AsyncClient, conn, board: str) -> int:
    from src.ingestors.ats_poller import _get_board_health, _record_board_health, _should_skip_board

    health = await asyncio.to_thread(_get_board_health, "pinpoint", board)
    if _should_skip_board(health):
        return 0
    headers = {"If-None-Match": health["etag"]} if (health and health.get("etag")) else None

    url = f"https://{board}.pinpointhq.com/postings.json"
    resp = await get_with_retry(client, url, headers=headers)
    if resp.status_code == 304:
        await asyncio.to_thread(_record_board_health, "pinpoint", board, 304, 0, health.get("etag"))
        return 0
    if resp.status_code != 200:
        await asyncio.to_thread(_record_board_health, "pinpoint", board, resp.status_code, 0)
        return 0

    payload = resp.json()
    postings = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(postings, list):
        return 0

    added = 0
    seen_ext_ids: list[str] = []
    comp_name = board.capitalize()

    for p in postings:
        ext_id = str(p.get("id") or "").strip()
        if ext_id:
            seen_ext_ids.append(ext_id)
        title = str(p.get("title") or "").strip()
        loc_obj = p.get("location") if isinstance(p.get("location"), dict) else {}
        loc_base = ", ".join(filter(None, [loc_obj.get("city") or "", loc_obj.get("province") or ""])) or str(
            loc_obj.get("name") or ""
        )
        wp = str(p.get("workplace_type") or "").strip().lower()
        is_rem = wp == "remote"
        loc = ", ".join(filter(None, [loc_base, wp.capitalize() if wp else ""]))
        raw_body = "\n".join(
            str(p.get(k) or "")
            for k in ("description", "key_responsibilities", "skills_knowledge_expertise", "benefits")
        )
        jd = clean_html(raw_body)

        if matches_basic_filters(title, loc, jd_text=jd, is_remote=True if is_rem else None):
            wm = _extract_wm(title, loc, jd, is_remote=True if is_rem else None)
            email_hint = extract_public_hiring_email(jd)
            if await _insert_async(
                conn,
                "pinpoint",
                comp_name,
                title,
                loc,
                str(p.get("url") or f"https://{board}.pinpointhq.com/en/postings/{ext_id}"),
                jd,
                work_mode=wm,
                external_job_id=ext_id or None,
                hiring_contact_email=email_hint,
            ):
                added += 1

    if seen_ext_ids:
        await asyncio.to_thread(mark_unseen_board_jobs_closed, conn, "pinpoint", comp_name, seen_ext_ids)
    await asyncio.to_thread(_record_board_health, "pinpoint", board, 200, added, resp.headers.get("etag"), comp_name)
    return added


# ==============================================================================
# 3. Breezy HR (/json listing + FetchNew ld+json detail hydration)
# ==============================================================================
async def poll_breezy(client: httpx.AsyncClient, conn, board: str) -> int:
    from src.ingestors.ats_poller import _get_board_health, _record_board_health, _should_skip_board

    health = await asyncio.to_thread(_get_board_health, "breezy", board)
    if _should_skip_board(health):
        return 0
    headers = {"If-None-Match": health["etag"]} if (health and health.get("etag")) else None

    url = f"https://{board}.breezy.hr/json"
    resp = await get_with_retry(client, url, headers=headers)
    if resp.status_code == 304:
        await asyncio.to_thread(_record_board_health, "breezy", board, 304, 0, health.get("etag"))
        return 0
    if resp.status_code != 200:
        await asyncio.to_thread(_record_board_health, "breezy", board, resp.status_code, 0)
        return 0

    postings = resp.json()
    if not isinstance(postings, list):
        return 0

    added = 0
    seen_ext_ids: list[str] = []
    max_hrs = _max_age_hours()
    comp_name = board.capitalize()

    for p in postings:
        ext_id = str(p.get("id") or "").strip()
        if ext_id:
            seen_ext_ids.append(ext_id)
        if not is_timestamp_fresh(p.get("published_date"), max_hrs):
            continue
        title = str(p.get("name") or "").strip()
        loc_obj = p.get("location") if isinstance(p.get("location"), dict) else {}
        country_obj = loc_obj.get("country") if isinstance(loc_obj.get("country"), dict) else {}
        is_rem = bool(loc_obj.get("is_remote"))
        loc = ", ".join(
            filter(
                None,
                [
                    str(loc_obj.get("city") or ""),
                    str(country_obj.get("name") or ""),
                    "Remote" if is_rem else "",
                ],
            )
        )
        if not matches_basic_filters(title, loc, is_remote=True if is_rem else None):
            continue

        # FetchNew: skip detail HTML fetch for already-stored positions!
        if ext_id and await asyncio.to_thread(touch_existing_external_job, conn, "breezy", ext_id):
            continue

        job_url = str(p.get("url") or "").strip()
        jd = ""
        if job_url:
            try:
                det_resp = await get_with_retry(client, job_url)
                if det_resp.status_code == 200:
                    jd = _extract_ld_job_description(det_resp.text)
            except Exception as e:
                logger.debug("Breezy detail fetch failed for %s: %s", job_url, e)

        if not matches_basic_filters(title, loc, jd_text=jd, is_remote=True if is_rem else None):
            continue

        wm = _extract_wm(title, loc, jd, is_remote=True if is_rem else None)
        email_hint = extract_public_hiring_email(jd)
        if await _insert_async(
            conn,
            "breezy",
            comp_name,
            title,
            loc,
            job_url,
            jd,
            work_mode=wm,
            external_job_id=ext_id or None,
            hiring_contact_email=email_hint,
        ):
            added += 1

    if seen_ext_ids:
        await asyncio.to_thread(mark_unseen_board_jobs_closed, conn, "breezy", comp_name, seen_ext_ids)
    await asyncio.to_thread(_record_board_health, "breezy", board, 200, added, resp.headers.get("etag"), comp_name)
    return added


# ==============================================================================
# 4. BambooHR (/careers/list + gone-redirect detection + FetchNew /detail)
# ==============================================================================
_BAMBOO_LOC_TYPE = {"0": "onsite", "1": "remote", "2": "hybrid"}


async def poll_bamboohr(client: httpx.AsyncClient, conn, board: str) -> int:
    from src.ingestors.ats_poller import _get_board_health, _record_board_health, _should_skip_board

    health = await asyncio.to_thread(_get_board_health, "bamboohr", board)
    if _should_skip_board(health):
        return 0

    url = f"https://{board}.bamboohr.com/careers/list"
    resp = await get_with_retry(client, url)
    # BambooHR signals retired/non-existent boards by redirecting off /careers (e.g. to login.php or www.bamboohr.com)
    final_url = str(resp.url)
    expected_prefix = f"https://{board.lower()}.bamboohr.com/careers"
    if resp.status_code != 200 or not final_url.lower().startswith(expected_prefix):
        code = 410 if resp.status_code == 200 else resp.status_code
        await asyncio.to_thread(_record_board_health, "bamboohr", board, code, 0)
        return 0

    try:
        payload = resp.json()
    except Exception:
        await asyncio.to_thread(_record_board_health, "bamboohr", board, 410, 0)
        return 0

    postings = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(postings, list):
        return 0

    added = 0
    seen_ext_ids: list[str] = []
    max_hrs = _max_age_hours()
    comp_name = board.capitalize()

    for p in postings:
        ext_id = str(p.get("id") or "").strip()
        if ext_id:
            seen_ext_ids.append(ext_id)
        title = str(p.get("jobOpeningName") or "").strip()
        if not _title_passes_fast(title):
            continue

        # FetchNew incremental skip before detail request
        if ext_id and await asyncio.to_thread(touch_existing_external_job, conn, "bamboohr", ext_id):
            continue

        loc_type = _BAMBOO_LOC_TYPE.get(str(p.get("locationType") or "").strip(), "")
        is_rem = (loc_type == "remote") or bool(p.get("isRemote"))

        det_url = f"https://{board}.bamboohr.com/careers/{ext_id}/detail"
        det_resp = await get_with_retry(client, det_url)
        if det_resp.status_code != 200:
            continue
        try:
            jo = (det_resp.json().get("result") or {}).get("jobOpening") or {}
        except Exception as e:
            logger.debug("BambooHR detail decode skipped for %s/%s: %s", board, ext_id, e)
            continue

        share_url = str(jo.get("jobOpeningShareUrl") or "").strip()
        if not share_url:
            continue
        if not is_timestamp_fresh(jo.get("datePosted"), max_hrs):
            continue

        loc_obj = jo.get("location") if isinstance(jo.get("location"), dict) else {}
        loc = ", ".join(
            filter(
                None,
                [
                    str(loc_obj.get("city") or ""),
                    str(loc_obj.get("state") or ""),
                    str(loc_obj.get("addressCountry") or ""),
                    loc_type.capitalize() if loc_type else ("Remote" if is_rem else ""),
                ],
            )
        )
        jd = clean_html(str(jo.get("description") or ""))

        if matches_basic_filters(title, loc, jd_text=jd, is_remote=True if is_rem else None):
            wm = loc_type or _extract_wm(title, loc, jd, is_remote=True if is_rem else None)
            email_hint = extract_public_hiring_email(jd)
            if await _insert_async(
                conn,
                "bamboohr",
                comp_name,
                title,
                loc,
                share_url,
                jd,
                work_mode=wm,
                external_job_id=ext_id or None,
                hiring_contact_email=email_hint,
            ):
                added += 1

    if seen_ext_ids:
        await asyncio.to_thread(mark_unseen_board_jobs_closed, conn, "bamboohr", comp_name, seen_ext_ids)
    await asyncio.to_thread(_record_board_health, "bamboohr", board, 200, added, None, comp_name)
    return added


# ==============================================================================
# 5. Personio (Single-Call XML Feed with English fallback)
# ==============================================================================
def _parse_personio_xml(xml_text: str) -> list[dict]:
    if not xml_text or "<workzag-jobs" not in xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out: list[dict] = []
    for pos in root.findall("position"):
        pid = (pos.findtext("id") or "").strip()
        name = (pos.findtext("name") or "").strip()
        office = (pos.findtext("office") or "").strip()
        created = (pos.findtext("createdAt") or "").strip()
        desc_parts = [
            (val.text or "")
            for val in pos.findall("./jobDescriptions/jobDescription/value")
            if val.text
        ]
        out.append({
            "id": pid,
            "name": name,
            "office": office,
            "created_at": created,
            "body_html": "\n".join(desc_parts),
        })
    return out


async def poll_personio(client: httpx.AsyncClient, conn, board: str) -> int:
    from src.ingestors.ats_poller import _get_board_health, _record_board_health, _should_skip_board

    health = await asyncio.to_thread(_get_board_health, "personio", board)
    if _should_skip_board(health):
        return 0
    headers = {"If-None-Match": health["etag"]} if (health and health.get("etag")) else None

    host = f"https://{board}.jobs.personio.com"
    resp = await get_with_retry(client, f"{host}/xml", headers=headers)
    if resp.status_code == 304:
        await asyncio.to_thread(_record_board_health, "personio", board, 304, 0, health.get("etag"))
        return 0
    if resp.status_code != 200:
        await asyncio.to_thread(_record_board_health, "personio", board, resp.status_code, 0)
        return 0

    positions = _parse_personio_xml(resp.text)
    en_bodies: dict[str, str] = {}
    if positions and any(not p["body_html"].strip() for p in positions):
        try:
            en_resp = await get_with_retry(client, f"{host}/xml?language=en")
            if en_resp.status_code == 200:
                for ep in _parse_personio_xml(en_resp.text):
                    if ep["id"] and ep["body_html"].strip():
                        en_bodies[ep["id"]] = ep["body_html"]
        except Exception:
            pass

    added = 0
    seen_ext_ids: list[str] = []
    max_hrs = _max_age_hours()
    comp_name = board.capitalize()

    for p in positions:
        ext_id = p["id"]
        if ext_id:
            seen_ext_ids.append(ext_id)
        if not is_timestamp_fresh(p["created_at"], max_hrs):
            continue
        title = p["name"]
        loc = p["office"]
        raw_html = p["body_html"] or en_bodies.get(ext_id, "")
        jd = clean_html(raw_html)
        if matches_basic_filters(title, loc, jd_text=jd):
            wm = _extract_wm(title, loc, jd)
            email_hint = extract_public_hiring_email(jd)
            if await _insert_async(
                conn,
                "personio",
                comp_name,
                title,
                loc,
                f"{host}/job/{ext_id}",
                jd,
                work_mode=wm,
                external_job_id=ext_id or None,
                hiring_contact_email=email_hint,
            ):
                added += 1

    if seen_ext_ids:
        await asyncio.to_thread(mark_unseen_board_jobs_closed, conn, "personio", comp_name, seen_ext_ids)
    await asyncio.to_thread(_record_board_health, "personio", board, 200, added, resp.headers.get("etag"), comp_name)
    return added


# ==============================================================================
# 6. Rippling ATS (ats.rippling.com + FetchNew detail hydration)
# ==============================================================================
async def poll_rippling(client: httpx.AsyncClient, conn, board: str) -> int:
    from src.ingestors.ats_poller import _get_board_health, _record_board_health, _should_skip_board

    health = await asyncio.to_thread(_get_board_health, "rippling", board)
    if _should_skip_board(health):
        return 0
    headers = {"If-None-Match": health["etag"]} if (health and health.get("etag")) else None

    base = f"https://ats.rippling.com/api/v1/board/{board}/jobs"
    resp = await get_with_retry(client, base, headers=headers)
    if resp.status_code == 304:
        await asyncio.to_thread(_record_board_health, "rippling", board, 304, 0, health.get("etag"))
        return 0
    if resp.status_code != 200:
        await asyncio.to_thread(_record_board_health, "rippling", board, resp.status_code, 0)
        return 0

    postings = resp.json()
    if not isinstance(postings, list):
        return 0

    added = 0
    seen_ext_ids: list[str] = []
    max_hrs = _max_age_hours()
    comp_name = board.capitalize()

    for p in postings:
        ext_id = str(p.get("uuid") or "").strip()
        if ext_id:
            seen_ext_ids.append(ext_id)
        title = str(p.get("name") or "").strip()
        wl = p.get("workLocation") if isinstance(p.get("workLocation"), dict) else {}
        loc = str(wl.get("label") or "").strip()
        if not matches_basic_filters(title, loc):
            continue

        # FetchNew incremental skip before detail fetch
        if ext_id and await asyncio.to_thread(touch_existing_external_job, conn, "rippling", ext_id):
            continue

        det_resp = await get_with_retry(client, f"{base}/{ext_id}")
        if det_resp.status_code != 200:
            continue
        det = det_resp.json()
        if not is_timestamp_fresh(det.get("createdOn"), max_hrs):
            continue
        desc_obj = det.get("description") if isinstance(det.get("description"), dict) else {}
        jd = clean_html(str(desc_obj.get("role") or ""))

        if not matches_basic_filters(title, loc, jd_text=jd):
            continue

        wm = _extract_wm(title, loc, jd)
        email_hint = extract_public_hiring_email(jd)
        if await _insert_async(
            conn,
            "rippling",
            comp_name,
            title,
            loc,
            str(p.get("url") or f"https://ats.rippling.com/{board}/jobs/{ext_id}"),
            jd,
            work_mode=wm,
            external_job_id=ext_id or None,
            hiring_contact_email=email_hint,
        ):
            added += 1

    if seen_ext_ids:
        await asyncio.to_thread(mark_unseen_board_jobs_closed, conn, "rippling", comp_name, seen_ext_ids)
    await asyncio.to_thread(_record_board_health, "rippling", board, 200, added, resp.headers.get("etag"), comp_name)
    return added


# ==============================================================================
# 7. Himalayas Public Remote Feed (with direct ATS board auto-registration)
# ==============================================================================
async def poll_himalayas(client: httpx.AsyncClient, conn) -> int:
    url = "https://himalayas.app/jobs/api?limit=50"
    resp = await get_with_retry(client, url)
    if resp.status_code != 200:
        return 0
    payload = resp.json()
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        return 0

    added = 0
    max_hrs = _max_age_hours()
    for job in jobs:
        if not is_timestamp_fresh(job.get("pubDate"), max_hrs):
            continue
        title = str(job.get("title") or "").strip()
        company = str(job.get("companyName") or "HimalayasCompany").strip()
        restrictions = [str(r).strip() for r in (job.get("locationRestrictions") or []) if str(r).strip()]
        loc = (", ".join(restrictions) + ", Remote") if restrictions else "Remote, Worldwide"
        jd = clean_html(str(job.get("description") or ""))
        apply_url = str(job.get("applicationLink") or job.get("guid") or "").strip()

        if apply_url:
            await asyncio.to_thread(register_discovered_board, apply_url)

        if matches_basic_filters(title, loc, jd_text=jd, is_remote=True):
            email_hint = extract_public_hiring_email(jd)
            ext_id = str(job.get("guid") or job.get("applicationLink") or "")[:250] or None
            if await _insert_async(
                conn,
                "himalayas",
                company,
                title,
                loc,
                apply_url,
                jd,
                work_mode="remote",
                external_job_id=ext_id,
                hiring_contact_email=email_hint,
            ):
                added += 1
    return added
