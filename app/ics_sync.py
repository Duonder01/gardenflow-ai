from __future__ import annotations

import re
import time
from datetime import datetime
from typing import Optional

import httpx
from sqlalchemy.orm import Session

from app.industries import get_industry_profile
from app.models import AppSetting, CompanyAccount, Job, Zone
from app.scheduler import _sc, rebalance_schedule


def _unescape_ics(val: str) -> str:
    return (
        val.replace("\\n", " ")
        .replace("\\N", " ")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
        .strip()
    )


def _parse_ics_dt(raw: str) -> tuple[str, Optional[int]]:
    """Return (YYYY-MM-DD, minute_of_day_or_None) from an iCalendar DTSTART/DTEND value."""
    v = raw.strip()
    m_dt = re.search(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})", v)
    if m_dt:
        yr, mo, dy, hr, mn = m_dt.groups()
        return f"{yr}-{mo}-{dy}", int(hr) * 60 + int(mn)
    m_d = re.search(r"(\d{4})(\d{2})(\d{2})", v)
    if m_d:
        yr, mo, dy = m_d.groups()
        return f"{yr}-{mo}-{dy}", None
    return "", None


def parse_ics_events(ics_text: str, target_date: str, default_job_type: str = "service_call", industry_job_types: list[str] | None = None) -> list[dict]:
    """Parse VEVENT blocks from an .ics feed matching target_date."""
    unfolded = re.sub(r"\r?\n[ \t]", "", ics_text or "")
    lines = unfolded.splitlines()

    events: list[dict] = []
    cur: dict[str, str] | None = None

    for line in lines:
        s = line.strip()
        if s == "BEGIN:VEVENT":
            cur = {}
            continue
        if s == "END:VEVENT":
            if cur is not None:
                dt_start_raw = cur.get("DTSTART", "")
                d_str, start_min = _parse_ics_dt(dt_start_raw)
                if d_str == target_date:
                    _, end_min = _parse_ics_dt(cur.get("DTEND", ""))
                    dur = 60
                    if start_min is not None and end_min is not None and end_min > start_min:
                        dur = max(15, min(480, end_min - start_min))
                    summary = _unescape_ics(cur.get("SUMMARY", "")) or "Scheduled Visit"
                    location = _unescape_ics(cur.get("LOCATION", "")) or "TBD"
                    desc = _unescape_ics(cur.get("DESCRIPTION", ""))
                    uid = cur.get("UID", "").strip() or f"{d_str}:{summary}:{start_min}"

                    jtype = default_job_type
                    low_combo = f"{summary} {desc}".lower()
                    for jt in (industry_job_types or []):
                        if jt.replace("_", " ") in low_combo or jt in low_combo:
                            jtype = jt
                            break

                    events.append({
                        "external_uid": uid[:160],
                        "client_name": summary[:120],
                        "address": location[:200],
                        "job_type": jtype,
                        "duration_minutes": dur,
                        "window_start": start_min,
                        "window_end": end_min if (end_min and start_min and end_min > start_min) else None,
                        "notes": desc[:500],
                    })
            cur = None
            continue
        if cur is not None and ":" in line:
            key_part, val = line.split(":", 1)
            prop = key_part.split(";", 1)[0].strip().upper()
            if prop in ("UID", "SUMMARY", "LOCATION", "DESCRIPTION", "DTSTART", "DTEND"):
                cur[prop] = val

    return events


def sync_calendar_feed(db: Session, company: CompanyAccount, target_date: str, force: bool = False) -> dict:
    """Auto-sync new visits for target_date from the company's saved Jobber/LMN/Google .ics feed URL."""
    cid = company.id
    url_row = _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == "calendar_feed_url").first()
    feed_url = (url_row.value or "").strip() if url_row else ""
    if not feed_url:
        return {"ok": True, "configured": False, "synced": False, "added": 0, "message": "No calendar feed configured."}

    if feed_url.lower().startswith("webcal://"):
        feed_url = "https://" + feed_url[9:]

    ts_key = f"calendar_last_sync:{target_date}"
    ts_row = _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == ts_key).first()
    now_ts = int(time.time())
    if not force and ts_row and ts_row.value.isdigit() and (now_ts - int(ts_row.value)) < 300:
        return {"ok": True, "configured": True, "synced": False, "added": 0, "message": "Recently synced."}

    try:
        resp = httpx.get(feed_url, timeout=6.0, follow_redirects=True)
        resp.raise_for_status()
        ics_text = resp.text
    except Exception as exc:
        return {"ok": False, "configured": True, "synced": False, "added": 0, "message": f"Feed sync failed: {str(exc)[:100]}"}

    prof = get_industry_profile(company.industry)
    jtypes = [jt["value"] for jt in prof.get("job_types", [])]
    def_jt = jtypes[0] if jtypes else "service_call"

    events = parse_ics_events(ics_text, target_date, default_job_type=def_jt, industry_job_types=jtypes)
    existing_uids = {
        j.external_uid
        for j in _sc(db.query(Job), Job, cid).filter(Job.scheduled_date == target_date).all()
        if j.external_uid
    }
    zones = [z.name for z in _sc(db.query(Zone), Zone, cid).all()]
    default_zone = zones[0] if zones else "Main Area"

    added = 0
    for ev in events:
        if ev["external_uid"] in existing_uids:
            continue
        loc_low = (ev["address"] or "").lower()
        matched_zone = next((z for z in zones if z.lower() in loc_low), default_zone)
        db.add(
            Job(
                company_id=cid,
                external_uid=ev["external_uid"],
                client_name=ev["client_name"],
                address=ev["address"],
                zone=matched_zone,
                job_type=ev["job_type"],
                duration_minutes=ev["duration_minutes"],
                required_workers=2,
                required_vehicle_type="any",
                required_skill=ev["job_type"],
                window_start=ev["window_start"],
                window_end=ev["window_end"],
                scheduled_date=target_date,
                status="unassigned",
                notes=ev["notes"],
            )
        )
        existing_uids.add(ev["external_uid"])
        added += 1

    if ts_row:
        ts_row.value = str(now_ts)
    else:
        db.add(AppSetting(company_id=cid, key=ts_key, value=str(now_ts)))
    db.commit()

    if added > 0:
        rebalance_schedule(db, target_date, reason=f"Auto-synced {added} visit(s) from calendar feed", company_id=cid)

    return {
        "ok": True,
        "configured": True,
        "synced": True,
        "added": added,
        "message": f"Synced {added} new visit(s) for {target_date}." if added else f"Schedule up to date ({len(events)} feed event(s) checked).",
    }
