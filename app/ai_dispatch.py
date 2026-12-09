from __future__ import annotations

import asyncio
import json
import os
import re
import httpx
from sqlalchemy.orm import Session

from datetime import date, timedelta, datetime
from app.industries import get_industry_profile
from app.models import EventLog, Job, Team, Vehicle, Worker, WorkerAvailability, Zone
from app.scheduler import (
    _cascade_team_times,
    _sc,
    auto_form_daily_teams,
    capture_snapshot,
    create_job_with_recurrence,
    get_schedule_settings,
    get_warnings,
    handle_rain_out,
    handle_sick_call,
    handle_team_delay,
    handle_vehicle_issue,
    handle_vehicle_restriction,
    rebalance_schedule,
    undo_last_change,
)
from app.models import AppSetting, Client, CompanyAccount, EventLog


def _build_context(db: Session, target_date: str | None = None, company_id: int | None = None, prompt_text: str = "") -> dict:
    d = target_date or date.today().isoformat()
    try:
        tom = (date.fromisoformat(d) + timedelta(days=1)).isoformat()
    except ValueError:
        tom = d
    jobs_q = _sc(db.query(Job), Job, company_id).filter(Job.scheduled_date == d)
    ws, we, bb, _ = get_schedule_settings(db, company_id=company_id)
    avails = _sc(db.query(WorkerAvailability), WorkerAvailability, company_id).filter(WorkerAvailability.date == d).all()
    tom_avails = _sc(db.query(WorkerAvailability), WorkerAvailability, company_id).filter(WorkerAvailability.date == tom).all()
    acc = db.query(CompanyAccount).filter(CompanyAccount.id == company_id).first() if company_id else None

    p_low = (prompt_text or "").lower()
    all_clients = _sc(db.query(Client), Client, company_id).order_by(Client.name.asc()).limit(100).all()
    matched_clients = [c for c in all_clients if c.name and c.name.lower() in p_low]
    if not matched_clients and any(k in p_low for k in ("add", "new", "schedule", "client", "book")):
        matched_clients = all_clients[:10]

    return {
        "industry": acc.industry if acc else "landscaping",
        "target_date": d,
        "tomorrow_date": tom,
        "settings": {"work_start_min": ws, "work_end_min": we, "break_buffer_min": bb},
        "warnings": [w["message"] for w in get_warnings(db, d, company_id=company_id)],
        "zones": [z.name for z in _sc(db.query(Zone), Zone, company_id).all()],
        "saved_clients": [
            {
                "name": c.name,
                "address": c.address,
                "zone": c.zone,
                "access_code": c.access_code,
                "default_job_type": c.default_job_type,
                "default_duration": c.default_duration,
                "notes": c.notes,
            }
            for c in matched_clients
        ],
        "workers": [
            {"id": w.id, "name": w.name, "status": w.status, "team_id": w.team_id, "can_drive": w.can_drive, "skills": w.skills}
            for w in _sc(db.query(Worker), Worker, company_id).all()
        ],
        "worker_availabilities_today": [
            {"worker_id": a.worker_id, "from_min": a.available_from, "until_min": a.available_until, "note": a.note}
            for a in avails
        ],
        "worker_availabilities_tomorrow": [
            {"worker_id": a.worker_id, "from_min": a.available_from, "until_min": a.available_until, "note": a.note}
            for a in tom_avails
        ],
        "teams": [
            {"id": t.id, "name": t.name, "active": t.active, "home_zone": t.home_zone, "vehicle_id": t.vehicle_id, "delay_minutes": t.delay_minutes}
            for t in _sc(db.query(Team), Team, company_id).all()
        ],
        "vehicles": [
            {"id": v.id, "name": v.name, "type": v.vehicle_type, "capacity": v.capacity, "equipment": v.equipment, "status": v.status}
            for v in _sc(db.query(Vehicle), Vehicle, company_id).all()
        ],
        "jobs": [
            {
                "id": j.id,
                "client_name": j.client_name,
                "address": j.address,
                "zone": j.zone,
                "job_type": j.job_type,
                "start_minute": j.start_minute,
                "duration_minutes": j.duration_minutes,
                "assigned_team_id": j.assigned_team_id,
                "required_workers": j.required_workers,
                "required_vehicle_type": j.required_vehicle_type,
                "required_equipment": j.required_equipment,
                "required_skill": j.required_skill,
                "priority": j.priority,
                "window_start": j.window_start,
                "window_end": j.window_end,
                "building_type": j.building_type,
                "access_code": j.access_code,
                "client_present": j.client_present,
                "notes": j.notes,
                "status": j.status,
            }
            for j in jobs_q.all()
        ],
    }


def _match_workers(lower: str, workers: list[dict]) -> tuple[list[dict], list[str]]:
    """Return exact/first-name matches; flag ambiguous first names if >1 worker shares it."""
    exact = [w for w in workers if w["name"].lower() in lower]
    if exact:
        return exact, []

    matched = []
    ambiguous = []
    seen_first: dict[str, list[dict]] = {}
    for w in workers:
        first = w["name"].split()[0].lower()
        seen_first.setdefault(first, []).append(w)

    for first, group in seen_first.items():
        if re.search(rf"\b{re.escape(first)}\b", lower):
            if len(group) > 1:
                ambiguous.extend([g["name"] for g in group])
            else:
                matched.append(group[0])
    return matched, ambiguous


def _parse_time_to_min(hhmm: str, ampm: str = "") -> int:
    parts = hhmm.split(":")
    h = int(parts[0])
    m = int(parts[1]) if len(parts) > 1 else 0
    ap = ampm.lower().strip()
    if ap == "pm" and h < 12:
        h += 12
    elif ap == "am" and h == 12:
        h = 0
    return h * 60 + m


def _parse_date_in_text(text: str, default_date: str) -> str:
    iso = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text)
    if iso:
        return iso.group(1)
    m = re.search(
        r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\b",
        text,
        re.IGNORECASE,
    )
    if m:
        months = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
        mon = months[m.group(1).lower()[:3]]
        day = int(m.group(2))
        yr = int(m.group(3)) if m.group(3) else date.fromisoformat(default_date).year
        return date(yr, mon, day).isoformat()
    return default_date


def _fallback_parse(text: str, ctx: dict, target_date: str = "") -> tuple[list[dict], str | None]:
    """Deterministic natural-language parser so dispatch works even without an LLM API key."""
    lower = text.lower()
    actions: list[dict] = []

    if any(k in lower for k in ["undo", "revert", "go back"]):
        return [{"action": "undo"}], None

    if any(k in lower for k in ["rain out", "rain-out", "rained out", "rainout", "postpone today", "postpone day", "snow day", "weather delay"]):
        return [{"action": "rain_out"}], None

    if any(k in lower for k in ["auto form", "auto-form", "form teams", "build teams", "remake teams"]):
        return [{"action": "auto_form_teams"}], None

    if any(k in lower for k in ["rebalance", "optimize", "re-optimize", "reoptimize"]):
        return [{"action": "rebalance"}], None

    if any(k in lower for k in ["clean up", "cleanup", "fix typos", "fix locations", "clean locations"]):
        return [{"action": "cleanup_locations"}], None

    # 0. Check for date-specific partial availability (e.g. "John can only work until 13:30 on Dec 12th")
    until_m = re.search(r"(?:until|leave(?:s)?\s+at|off\s+at)\s+(\d{1,2}(?::\d{2})?)\s*(am|pm)?", lower)
    from_m = re.search(r"(?:from|start(?:s)?\s+at|available\s+after)\s+(\d{1,2}(?::\d{2})?)\s*(am|pm)?", lower)
    if until_m or from_m:
        matched, ambiguous = _match_workers(lower, ctx["workers"])
        if ambiguous:
            return [], f"Multiple workers match that first name ({', '.join(ambiguous)}). Please use their full name."
        if matched:
            avail_date = _parse_date_in_text(text, target_date or date.today().isoformat())
            a_until = _parse_time_to_min(until_m.group(1), until_m.group(2) or "") if until_m else None
            a_from = _parse_time_to_min(from_m.group(1), from_m.group(2) or "") if from_m else None
            for w in matched:
                actions.append({
                    "action": "set_worker_availability",
                    "worker_id": w["id"],
                    "date": avail_date,
                    "available_from": a_from,
                    "available_until": a_until,
                    "note": text.strip(),
                })
            return actions, None

    # Helper: match jobs & teams mentioned by name in text
    def _match_jobs() -> list[dict]:
        return [j for j in ctx.get("jobs", []) if j["client_name"] and j["client_name"].lower() in lower]

    def _match_teams() -> list[dict]:
        found = []
        for t in ctx.get("teams", []):
            short = t["name"].lower().replace("team ", "")
            if t["name"].lower() in lower or re.search(rf"\b{re.escape(short)}\b", lower):
                found.append(t)
        return found

    # 1. Check for sick / out / absent worker
    if any(k in lower for k in ["sick", "called in", "out today", "absent", "off today", "can't make it", "cant make it"]):
        matched, ambiguous = _match_workers(lower, ctx["workers"])
        if ambiguous:
            return [], f"Multiple workers match that first name ({', '.join(ambiguous)}). Please use their full name."
        for w in matched:
            actions.append({"action": "sick_call", "worker_id": w["id"]})

    # 1b. Move worker to a different team (e.g. "move Sam to Team 2")
    if any(k in lower for k in ["move ", "put ", "switch ", "transfer "]):
        matched_w, ambiguous_w = _match_workers(lower, ctx["workers"])
        matched_t = _match_teams()
        if not ambiguous_w and matched_w and matched_t and not _match_jobs():
            for w in matched_w:
                actions.append({"action": "move_worker", "worker_id": w["id"], "team_id": matched_t[0]["id"], "status": "active"})

    # 2. Check for worker returning active
    if any(k in lower for k in ["is back", "came in", "available again"]):
        matched, ambiguous = _match_workers(lower, ctx["workers"])
        if ambiguous:
            return [], f"Multiple workers match that first name ({', '.join(ambiguous)}). Please use their full name."
        for w in matched:
            actions.append({"action": "worker_active", "worker_id": w["id"]})

    # 3. Team pause/activate or team delay
    if any(k in lower for k in ["pause ", "deactivate ", "disable "]) and _match_teams():
        for t in _match_teams():
            actions.append({"action": "toggle_team", "team_id": t["id"], "active": False})
    elif any(k in lower for k in ["activate ", "enable ", "resume "]) and _match_teams():
        for t in _match_teams():
            actions.append({"action": "toggle_team", "team_id": t["id"], "active": True})
    elif any(k in lower for k in ["behind", "late", "delay", "stuck in traffic", "running"]):
        m = re.search(r"(\d+)\s*(?:min|minute|minutes|m\b)", lower)
        mins = int(m.group(1)) if m else 30
        if "hour" in lower and not m:
            mins = 60
        for t in _match_teams():
            actions.append({"action": "team_delay", "team_id": t["id"], "delay_minutes": mins})

    # 3b. Job actions by client name (cancel, complete, reschedule to tomorrow/date, reassign team, duration/window/priority)
    matched_jobs = _match_jobs()
    if matched_jobs:
        base_d = target_date or date.today().isoformat()
        tom_d = (date.fromisoformat(base_d) + timedelta(days=1)).isoformat()
        for j in matched_jobs:
            if any(k in lower for k in ["cancel", "cancelled", "canceled", "delete", "remove "]):
                actions.append({"action": "delete_job", "job_id": j["id"], "reason": "Cancelled via dispatch"})
            elif any(k in lower for k in ["finished", "completed", "is done", "marked done", "mark done"]):
                actions.append({"action": "complete_job", "job_id": j["id"]})
            elif "tomorrow" in lower or _parse_date_in_text(text, base_d) != base_d:
                new_d = tom_d if "tomorrow" in lower else _parse_date_in_text(text, base_d)
                actions.append({"action": "reschedule_job", "job_id": j["id"], "new_date": new_d, "reason": text.strip()})
            elif _match_teams() and any(k in lower for k in ["move", "assign", "give ", "switch", "send "]):
                actions.append({"action": "reassign_job", "job_id": j["id"], "team_id": _match_teams()[0]["id"]})
            else:
                upd: dict = {"action": "update_job", "job_id": j["id"]}
                changed = False
                hm = re.search(r"(\d+(?:\.\d+)?)\s*(?:hr|hrs|hour|hours)\b", lower)
                mm = re.search(r"(\d+)\s*(?:min|minute|minutes)\b", lower)
                if hm:
                    upd["duration_minutes"] = int(float(hm.group(1)) * 60)
                    changed = True
                elif mm:
                    upd["duration_minutes"] = int(mm.group(1))
                    changed = True
                wm = re.search(r"(\d+)\s*(?:worker|workers|people|tech|techs|crew)\b", lower)
                if wm:
                    upd["required_workers"] = int(wm.group(1))
                    changed = True
                after_m = re.search(r"(?:after|from)\s+(\d{1,2}(?::\d{2})?)\s*(am|pm)?", lower)
                before_m = re.search(r"(?:before|by|until)\s+(\d{1,2}(?::\d{2})?)\s*(am|pm)?", lower)
                if after_m:
                    upd["window_start"] = _parse_time_to_min(after_m.group(1), after_m.group(2) or "")
                    changed = True
                if before_m:
                    upd["window_end"] = _parse_time_to_min(before_m.group(1), before_m.group(2) or "")
                    changed = True
                if "vip" in lower:
                    upd["priority"] = "vip"
                    changed = True
                elif "urgent" in lower or "high priority" in lower:
                    upd["priority"] = "high"
                    changed = True
                if changed:
                    actions.append(upd)

    # 4. Check for partial vehicle restriction (e.g. tailgate/bed door broke, can't hold mowers) or full breakdown
    if any(k in lower for k in ["tailgate", "back bed", "door", "slide out", "wheeled", "can't hold", "cant hold", "no mowers"]):
        for v in ctx["vehicles"]:
            short_v = v["name"].split("(")[0].strip().lower()
            if v["name"].lower() in lower or short_v in lower:
                actions.append({
                    "action": "vehicle_restrict",
                    "vehicle_id": v["id"],
                    "remove_equipment": ["mower_trailer"],
                    "restrict_tag": "no_wheeled",
                    "reason": "Cannot safely haul wheeled mowers",
                })
    elif any(k in lower for k in ["broke", "broken", "shop", "flat", "unavailable", "no access", "issue", "down", "maintenance"]):
        is_midday = any(k in lower for k in ["flat", "mid day", "mid-day", "midday", "rest of", "stranded", "on the road", "for the day"])
        for v in ctx["vehicles"]:
            short_v = v["name"].split("(")[0].strip().lower()
            if v["name"].lower() in lower or short_v in lower:
                actions.append({"action": "vehicle_issue", "vehicle_id": v["id"], "status": "maintenance", "midday": is_midday})

    # 5. Check for adding a job
    if any(k in lower for k in ["add job", "new job", "schedule a", "add a "]):
        dur_match = re.search(r"(\d+)\s*(?:min|minute|minutes)", lower)
        dur = int(dur_match.group(1)) if dur_match else 60
        req_v = "truck" if "truck" in lower else ("van" if "van" in lower else "any")
        req_eq = "chipper" if "chipper" in lower else ("mower_trailer" if "trailer" in lower else "")
        zone = ctx["zones"][0] if ctx.get("zones") else "Central"
        for z in ctx.get("zones", []):
            if z.lower() in lower:
                zone = z
                break

        addr_match = re.search(r"\bat\s+([0-9]+\s+[A-Za-z0-9\s.]+?)(?:\s+in\s+|,|$)", text, re.IGNORECASE)
        address = addr_match.group(1).strip() if addr_match else f"{zone} Area"

        client_match = re.search(r"for\s+([A-Z][A-Za-z.\s']+?)(?:\s+in\s+|\s+at\s+|,|$)", text)
        client = client_match.group(1).strip() if client_match else "New Client"

        prof = get_industry_profile(ctx.get("industry"))
        prof_types = [jt["value"] for jt in prof.get("job_types", [])]
        jtype = prof_types[0] if prof_types else "service_call"
        for jt in prof_types + ["mowing", "hedging", "tree_work", "planting", "pruning", "weeding", "cleanup", "maintenance", "diagnostic", "installation", "emergency"]:
            if jt.replace("_", " ") in lower or jt in lower:
                jtype = jt
                break

        rec = "none"
        if "biweekly" in lower or "bi-weekly" in lower or "every 2 weeks" in lower:
            rec = "biweekly"
        elif "weekly" in lower or "every week" in lower:
            rec = "weekly"
        elif "monthly" in lower or "every month" in lower:
            rec = "monthly"
        elif "yearly" in lower or "annual" in lower:
            rec = "yearly"

        btype = ""
        for bt in ["residential", "commercial", "hoa", "condo", "townhouse", "apartment"]:
            if bt in lower:
                btype = bt.upper() if bt == "hoa" else bt.title()
                break

        access_match = re.search(r"((?:gate\s*code|code|pin|key|lockbox)\s*[:#]?\s*[A-Za-z0-9#* -]+)", text, re.IGNORECASE)
        access_code = access_match.group(1).strip(" ,.") if access_match else ""

        client_present = ""
        if any(p in lower for p in ["won't be home", "wont be home", "not home", "nobody home", "no one home"]):
            client_present = "Not Home"
        elif any(p in lower for p in ["will be home", "client home", "is home", "be there"]):
            client_present = "Home"
        elif "call" in lower:
            client_present = "Call on Arrival"

        actions.append({
            "action": "add_job",
            "client_name": client,
            "address": address,
            "zone": zone,
            "job_type": jtype,
            "duration_minutes": dur,
            "required_workers": 3,
            "required_vehicle_type": req_v,
            "required_equipment": req_eq,
            "required_skill": jtype,
            "recurrence": rec,
            "building_type": btype,
            "access_code": access_code,
            "client_present": client_present,
            "notes": text.strip(),
            "priority": "high" if "urgent" in lower or "vip" in lower else "normal",
        })

    # 6. Explicit rebalance
    if not actions and any(k in lower for k in ["rebalance", "optimize", "fix schedule", "reschedule"]):
        actions.append({"action": "rebalance"})

    return actions, None


async def _llm_parse(text: str, ctx: dict) -> tuple[list[dict] | None, str | None]:
    """Use Gemini or OpenAI if an API key is configured; return (actions, error_reason)."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip().strip('"').strip("'")
    openai_key = os.getenv("OPENAI_API_KEY", "").strip().strip('"').strip("'")
    custom_url = os.getenv("CUSTOM_AI_URL", "").strip().strip('"').strip("'").rstrip("/")
    custom_key = os.getenv("CUSTOM_AI_KEY", "").strip().strip('"').strip("'")
    if custom_key.lower().startswith("bearer "):
        custom_key = custom_key[7:].strip()
    custom_model = os.getenv("CUSTOM_AI_MODEL", "qwen2.5:7b").strip().strip('"').strip("'")
    if not gemini_key and not openai_key and not custom_url:
        return None, "No external AI key configured (using built-in dispatch parser)"

    system_prompt = (
        "You are an intelligent AI dispatcher for a field-service company. "
        "Reason about ANY real-world situation (broken equipment, gas/fuel savings, client schedules, weather, worker swaps, partial restrictions, skill gaps, future availability) "
        "and output a JSON array of actions to fix the schedule.\n"
        "IMPORTANT REASONING RULES:\n"
        "1. Skills: Prefer teams with the exact required skill first. If NO active team today has the exact skill, NEVER drop/remove the job solely for missing that skill — assign it to the team with the closest related skill (e.g., hedging/pruning for tree_work, maintenance for diagnostic, weekly_service for green_pool, deep_clean for move_out) and explain the reasoning in a note.\n"
        "2. Tomorrow Specialists & Client Approval: Check workers who are off/sick today vs available tomorrow (`tomorrow_date`, `worker_availabilities_tomorrow`). If a specialist with the exact skill is off today but available tomorrow, suggest moving the job to tomorrow in a `note` action and explicitly ask if the client approves — ONLY use `reschedule_job` if the user confirmed the client is okay with moving it.\n"
        "3. Mid-Day Realism: If a vehicle gets a flat tire or breaks down mid-day / 'for the rest of the day' (or a team already has completed jobs today), set `\"midday\": true` on `vehicle_issue` so the stranded crew does NOT unrealistically teleport into a spare vehicle from the yard — instead their remaining jobs are offloaded to other active crews already out in the field. Do not swap workers across far-apart zones mid-day.\n"
        "You can combine high-level actions AND universal low-level edits:\n"
        '- {"action": "sick_call", "worker_id": <int>}\n'
        '- {"action": "worker_active", "worker_id": <int>}\n'
        '- {"action": "team_delay", "team_id": <int>, "delay_minutes": <int>}\n'
        '- {"action": "vehicle_issue", "vehicle_id": <int>, "status": "maintenance", "midday": <bool>}\n'
        '- {"action": "vehicle_restrict", "vehicle_id": <int>, "remove_equipment": [<str>], "restrict_tag": "no_wheeled", "reason": <str>}\n'
        '- {"action": "reassign_job", "job_id": <int>, "team_id": <int|null>, "start_minute": <int|null>, "notes": <str>}\n'
        '- {"action": "reschedule_job", "job_id": <int>, "new_date": "YYYY-MM-DD", "reason": <str>}  (only move a job to another date when the user confirms client approval or requests a date change)\n'
        '- {"action": "update_job", "job_id": <int>, "duration_minutes": <int|null>, "required_workers": <int|null>, "required_skill": <str|null>, "zone": <str|null>, "address": <str|null>, "job_type": <str|null>, "priority": <str|null>, "window_start": <int|null>, "window_end": <int|null>, "required_vehicle_type": <str|null>, "required_equipment": <str|null>, "building_type": <str|null>, "access_code": <str|null>, "client_present": <str|null>, "notes": <str|null>}\n'
        '- {"action": "complete_job", "job_id": <int>}\n'
        '- {"action": "delete_job", "job_id": <int>, "reason": <str>}  (use when a client cancels or a job must be removed)\n'
        '- {"action": "update_job_constraints", "job_id": <int>, "window_start": <int|null>, "window_end": <int|null>, "required_vehicle_type": <str|null>, "required_equipment": <str|null>, "notes": <str>}\n'
        '- {"action": "move_worker", "worker_id": <int>, "team_id": <int|null>, "status": "active"|"sick"|"off"}\n'
        '- {"action": "update_worker", "worker_id": <int>, "skills": <str|null>, "can_drive": <bool|null>}\n'
        '- {"action": "toggle_team", "team_id": <int>, "active": <bool>}\n'
        '- {"action": "set_worker_availability", "worker_id": <int>, "date": "YYYY-MM-DD", "available_from": <int|null>, "available_until": <int|null>, "note": <str>}  (use when a worker has limited hours on a specific future or current date, e.g. until 13:30 = 810)\n'
        '- {"action": "assign_vehicle", "team_id": <int>, "vehicle_id": <int|null>, "status": "available"|"maintenance"}\n'
        '- {"action": "add_job", "client_name": <str>, "address": <str>, "zone": <str>, "job_type": <str>, "duration_minutes": <int>, "required_workers": <int>, "required_vehicle_type": "any"|"truck"|"van", "required_equipment": <str>, "required_skill": <str>, "recurrence": "none"|"weekly"|"biweekly"|"monthly"|"yearly", "building_type": <str>, "access_code": <str>, "client_present": <str>, "notes": <str>, "priority": "normal"|"high"|"vip"}\n'
        '- {"action": "set_team_start", "team_id": <int>, "start_zone": <str>}\n'
        '- {"action": "update_settings", "work_start": <int>, "work_end": <int>, "break_buffer": <int>}\n'
        '- {"action": "auto_form_teams"}\n'
        '- {"action": "cleanup_locations"}  (use to fix typos in locations/zones, merge duplicates, or move street addresses out of zone names)\n'
        '- {"action": "rain_out"}\n'
        '- {"action": "undo"}\n'
        '- {"action": "rebalance"}\n'
        '- {"action": "note", "message": "<clear explanation of what you changed and why, or answer to a question>"}\n'
        f"Current state: {json.dumps(ctx, separators=(',', ':'))}\n"
        "Respond ONLY with a valid JSON array of action objects."
    )

    def _unwrap(data):
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            if isinstance(data.get("actions"), list):
                return data["actions"]
            if "action" in data:
                return [data]
        return None

    def _extract_json(raw: str):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE).strip()
        try:
            return json.loads(cleaned)
        except Exception:
            m = re.search(r"(\[.*\]|\{.*\})", cleaned, flags=re.S)
            if m:
                return json.loads(m.group(1))
            raise

    last_err: str | None = None
    try:
        async with httpx.AsyncClient(timeout=25.0) as client:
            if custom_url:
                c_base = custom_url[:-3] if custom_url.endswith("/v1") else custom_url
                c_headers = {"Authorization": f"Bearer {custom_key}"} if custom_key else {}
                if "openrouter.ai" in c_base.lower():
                    c_headers["HTTP-Referer"] = "https://fieldflow.app"
                    c_headers["X-Title"] = "FieldFlow"
                c_models = [custom_model]
                if "openrouter.ai" in c_base.lower() and custom_model != "openrouter/free":
                    c_models.append("openrouter/free")
                for cm in c_models:
                    try:
                        c_payload = {
                            "model": cm,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": text},
                            ],
                            "temperature": 0.1,
                            "max_tokens": 1500,
                        }
                        c_resp = await client.post(f"{c_base}/v1/chat/completions", headers=c_headers, json=c_payload, timeout=45.0)
                        if c_resp.status_code >= 400:
                            err_detail = ""
                            try:
                                err_detail = c_resp.json().get("error", {}).get("message", "")[:120]
                            except Exception:
                                err_detail = c_resp.text[:120]
                            last_err = f"Custom AI ({cm}) HTTP {c_resp.status_code}: {err_detail}"
                            continue
                        c_msg = (c_resp.json().get("choices") or [{}])[0].get("message") or {}
                        c_raw = (c_msg.get("content") or c_msg.get("reasoning") or c_msg.get("reasoning_content") or "").strip()
                        if not c_raw:
                            last_err = f"Custom AI ({cm}) returned empty response"
                            continue
                        c_unwrapped = _unwrap(_extract_json(c_raw))
                        if c_unwrapped is not None:
                            return c_unwrapped, None
                        last_err = f"Custom AI ({cm}) returned unexpected JSON shape"
                    except Exception as exc:
                        last_err = f"Custom AI ({cm}) error: {str(exc)[:100]}"

            if gemini_key:
                for model_name in ("gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"):
                    for attempt in range(2):
                        try:
                            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={gemini_key}"
                            payload = {
                                "contents": [{"parts": [{"text": f"{system_prompt}\n\nUser: {text}"}]}],
                                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
                            }
                            resp = await client.post(url, json=payload)
                            if resp.status_code in (429, 503) and attempt == 0:
                                await asyncio.sleep(0.8)
                                continue
                            if resp.status_code >= 400:
                                err_detail = ""
                                try:
                                    err_detail = resp.json().get("error", {}).get("message", "")[:120]
                                except Exception:
                                    err_detail = resp.text[:120]
                                last_err = f"Gemini ({model_name}) HTTP {resp.status_code}: {err_detail}"
                                break
                            data = resp.json()
                            parts = data["candidates"][0]["content"]["parts"]
                            raw = "".join(p.get("text", "") for p in parts).strip()
                            unwrapped = _unwrap(_extract_json(raw))
                            if unwrapped is not None:
                                return unwrapped, None
                            last_err = f"Gemini ({model_name}) returned unexpected JSON shape"
                            break
                        except Exception as exc:
                            last_err = f"Gemini ({model_name}) error: {str(exc)[:120]}"
                            break

            if openai_key:
                url = "https://api.openai.com/v1/chat/completions"
                headers = {"Authorization": f"Bearer {openai_key}"}
                payload = {
                    "model": "gpt-4o-mini",
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": text},
                    ],
                    "temperature": 0,
                }
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"].strip()
                unwrapped = _unwrap(_extract_json(raw))
                if unwrapped is not None:
                    return unwrapped, None
    except Exception as exc:
        last_err = f"LLM error: {str(exc)[:120]}"

    return None, last_err


async def process_dispatch_command(db: Session, text: str, target_date: str, company_id: int | None = None) -> dict:
    """Parse a natural-language dispatch command and execute the corresponding schedule updates."""
    t_low = text.strip().lower()
    if t_low in ("undo", "rebalance", "optimize"):
        act = "undo" if t_low == "undo" else "rebalance"
        return await execute_parsed_actions(db, [{"action": act}], target_date, mode="fast", company_id=company_id)

    ctx = _build_context(db, target_date, company_id=company_id, prompt_text=text)
    parsed, llm_err = await _llm_parse(text, ctx)
    mode = "llm"
    clarification = None
    if parsed is None:
        parsed, clarification = _fallback_parse(text, ctx, target_date=target_date)
        mode = "smart_parser"

    if clarification:
        return {
            "ok": False,
            "mode": mode,
            "summary": clarification,
            "actions_taken": [],
        }

    if not parsed:
        diag = f" (AI status: {llm_err})" if llm_err else ""
        return {
            "ok": False,
            "mode": mode,
            "summary": f"I couldn't match a specific worker, team, vehicle, or job in that message.{diag} Try naming the person (e.g. 'Sam is sick'), team ('Team 1 is 30 min late'), vehicle ('Van 1 is in the shop'), or 'postpone today'.",
            "actions_taken": [],
        }

    return await execute_parsed_actions(db, parsed, target_date, mode=mode, company_id=company_id)


async def execute_parsed_actions(db: Session, parsed: list[dict], target_date: str, mode: str = "smart_parser", company_id: int | None = None) -> dict:
    """Execute a list of high-level or universal low-level schedule actions with Undo snapshot support."""
    summaries: list[str] = []
    needs_cascade = False
    low_level_snap: str | None = None

    def ensure_snap():
        nonlocal low_level_snap
        if low_level_snap is None:
            low_level_snap = capture_snapshot(db, target_date=target_date, company_id=company_id)

    for act in parsed:
        kind = act.get("action")
        if kind == "note" and act.get("message"):
            summaries.append(str(act["message"]))
        elif kind == "undo":
            res = undo_last_change(db, company_id=company_id)
            summaries.append(res["summary"])
        elif kind == "rain_out":
            res = handle_rain_out(db, target_date, company_id=company_id)
            summaries.append(res["summary"])
        elif kind == "sick_call" and act.get("worker_id"):
            res = handle_sick_call(db, int(act["worker_id"]), target_date, company_id=company_id)
            summaries.append(res["summary"])
        elif kind == "worker_active" and act.get("worker_id"):
            ensure_snap()
            w = _sc(db.query(Worker), Worker, company_id).filter(Worker.id == int(act["worker_id"])).first()
            if w:
                w.status = "active"
                summaries.append(f"Marked {w.name} as active.")
        elif kind == "move_worker" and act.get("worker_id"):
            ensure_snap()
            w = _sc(db.query(Worker), Worker, company_id).filter(Worker.id == int(act["worker_id"])).first()
            if w:
                if "team_id" in act:
                    w.team_id = int(act["team_id"]) if act["team_id"] else None
                if act.get("status"):
                    w.status = act["status"]
                summaries.append(f"Updated {w.name} (team={w.team_id}, status={w.status}).")
        elif kind == "set_worker_availability" and act.get("worker_id"):
            ensure_snap()
            w = _sc(db.query(Worker), Worker, company_id).filter(Worker.id == int(act["worker_id"])).first()
            if w:
                av_date = act.get("date") or target_date
                existing = (
                    _sc(db.query(WorkerAvailability), WorkerAvailability, company_id)
                    .filter(WorkerAvailability.worker_id == w.id, WorkerAvailability.date == av_date)
                    .first()
                )
                if existing:
                    existing.available_from = act.get("available_from")
                    existing.available_until = act.get("available_until")
                    existing.note = act.get("note", "")
                else:
                    db.add(
                        WorkerAvailability(
                            company_id=company_id,
                            worker_id=w.id,
                            date=av_date,
                            available_from=act.get("available_from"),
                            available_until=act.get("available_until"),
                            note=act.get("note", ""),
                        )
                    )
                db.flush()
                if _sc(db.query(Job), Job, company_id).filter(Job.scheduled_date == av_date).count() > 0:
                    rebalance_schedule(db, av_date, reason=f"Availability ({w.name} on {av_date})", snap=low_level_snap, company_id=company_id)
                    low_level_snap = None
                summaries.append(f"Logged {w.name}'s availability for {av_date}: {act.get('note', 'updated hours')}.")
        elif kind == "assign_vehicle" and act.get("team_id"):
            ensure_snap()
            t = _sc(db.query(Team), Team, company_id).filter(Team.id == int(act["team_id"])).first()
            if t:
                t.vehicle_id = int(act["vehicle_id"]) if act.get("vehicle_id") else None
                if act.get("status") and t.vehicle:
                    t.vehicle.status = act["status"]
                needs_cascade = True
                summaries.append(f"Updated vehicle for {t.name}.")
        elif kind == "reassign_job" and act.get("job_id"):
            ensure_snap()
            j = _sc(db.query(Job), Job, company_id).filter(Job.id == int(act["job_id"])).first()
            if j:
                if "team_id" in act:
                    j.assigned_team_id = int(act["team_id"]) if act["team_id"] else None
                    j.status = "scheduled" if j.assigned_team_id else "unassigned"
                if act.get("start_minute") is not None:
                    j.start_minute = int(act["start_minute"])
                if act.get("notes"):
                    j.notes = f"{j.notes} | {act['notes']}".strip(" |")
                needs_cascade = True
                summaries.append(f"Updated job {j.client_name}.")
        elif kind == "reschedule_job" and act.get("job_id") and act.get("new_date"):
            ensure_snap()
            j = _sc(db.query(Job), Job, company_id).filter(Job.id == int(act["job_id"])).first()
            if j:
                old_date = j.scheduled_date
                new_date = str(act["new_date"]).strip()[:20]
                j.scheduled_date = new_date
                j.assigned_team_id = None
                j.start_minute = None
                j.status = "unassigned"
                if act.get("reason"):
                    j.notes = f"{j.notes} | Rescheduled from {old_date}: {act['reason']}".strip(" |")
                db.flush()
                rebalance_schedule(db, new_date, reason=f"Rescheduled {j.client_name} from {old_date}", snap=low_level_snap, company_id=company_id)
                needs_cascade = True
                summaries.append(f"Moved {j.client_name} from {old_date} to {new_date} and optimized {new_date}.")
        elif kind in ("update_job", "update_job_constraints") and act.get("job_id"):
            ensure_snap()
            j = _sc(db.query(Job), Job, company_id).filter(Job.id == int(act["job_id"])).first()
            if j:
                for field in [
                    "duration_minutes", "required_workers", "required_skill", "zone", "address",
                    "job_type", "priority", "window_start", "window_end", "required_vehicle_type",
                    "required_equipment", "building_type", "access_code", "client_present", "notes",
                ]:
                    if field in act and act[field] is not None:
                        setattr(j, field, act[field])
                needs_cascade = True
                summaries.append(f"Updated {j.client_name}.")
        elif kind == "complete_job" and act.get("job_id"):
            ensure_snap()
            j = _sc(db.query(Job), Job, company_id).filter(Job.id == int(act["job_id"])).first()
            if j:
                j.status = "completed"
                summaries.append(f"Marked {j.client_name} as completed.")
        elif kind == "delete_job" and act.get("job_id"):
            ensure_snap()
            j = _sc(db.query(Job), Job, company_id).filter(Job.id == int(act["job_id"])).first()
            if j:
                cname = j.client_name
                db.delete(j)
                needs_cascade = True
                summaries.append(f"Removed {cname} ({act.get('reason', 'cancelled')}).")
        elif kind == "update_worker" and act.get("worker_id"):
            ensure_snap()
            w = _sc(db.query(Worker), Worker, company_id).filter(Worker.id == int(act["worker_id"])).first()
            if w:
                if act.get("skills") is not None:
                    w.skills = str(act["skills"])
                if act.get("can_drive") is not None:
                    w.can_drive = bool(act["can_drive"])
                needs_cascade = True
                summaries.append(f"Updated worker {w.name}.")
        elif kind == "toggle_team" and act.get("team_id"):
            ensure_snap()
            t = _sc(db.query(Team), Team, company_id).filter(Team.id == int(act["team_id"])).first()
            if t:
                t.active = bool(act.get("active", True))
                db.flush()
                rebalance_schedule(db, target_date, reason=f"{'Activated' if t.active else 'Paused'} {t.name}", snap=low_level_snap, company_id=company_id)
                summaries.append(f"{'Activated' if t.active else 'Paused'} {t.name}.")
        elif kind == "team_delay" and act.get("team_id"):
            res = handle_team_delay(db, int(act["team_id"]), int(act.get("delay_minutes", 30)), target_date, company_id=company_id)
            summaries.append(res["summary"])
        elif kind == "vehicle_issue" and act.get("vehicle_id"):
            res = handle_vehicle_issue(
                db,
                int(act["vehicle_id"]),
                target_date,
                act.get("status", "maintenance"),
                company_id=company_id,
                midday=bool(act.get("midday", False)),
            )
            summaries.append(res["summary"])
        elif kind == "vehicle_restrict" and act.get("vehicle_id"):
            res = handle_vehicle_restriction(
                db,
                int(act["vehicle_id"]),
                target_date,
                remove_equipment=act.get("remove_equipment", ["mower_trailer"]),
                restrict_tag=act.get("restrict_tag", "no_wheeled"),
                reason=act.get("reason", "Cargo/tailgate restriction"),
                company_id=company_id,
            )
            summaries.append(res["summary"])
        elif kind == "add_job":
            zname = (act.get("zone") or "Central").strip()
            if zname and not _sc(db.query(Zone), Zone, company_id).filter(Zone.name == zname).first():
                db.add(Zone(company_id=company_id, name=zname))
                db.flush()
            res = create_job_with_recurrence(
                db,
                {
                    "client_name": act.get("client_name", "New Client"),
                    "address": act.get("address", "TBD"),
                    "zone": zname,
                    "job_type": act.get("job_type", "mowing"),
                    "duration_minutes": int(act.get("duration_minutes", 60)),
                    "required_workers": int(act.get("required_workers", 3)),
                    "required_vehicle_type": act.get("required_vehicle_type", "any"),
                    "required_equipment": act.get("required_equipment", ""),
                    "required_skill": act.get("required_skill", ""),
                    "recurrence": act.get("recurrence", "none"),
                    "building_type": act.get("building_type", ""),
                    "access_code": act.get("access_code", ""),
                    "client_present": act.get("client_present", ""),
                    "notes": act.get("notes", ""),
                    "priority": act.get("priority", "normal"),
                    "scheduled_date": target_date,
                },
                company_id=company_id,
            )
            summaries.append(f"Added job for {act.get('client_name', 'New Client')} ({res['occurrences']} occurrence(s)). {res['summary']}")
        elif kind == "auto_form_teams":
            res = auto_form_daily_teams(db, target_date, company_id=company_id)
            summaries.append(res["summary"])
        elif kind == "cleanup_locations":
            res = await run_location_cleanup(db, company_id=company_id)
            summaries.append(res["summary"])
        elif kind == "set_team_start" and act.get("team_id"):
            ensure_snap()
            t = _sc(db.query(Team), Team, company_id).filter(Team.id == int(act["team_id"])).first()
            if t:
                t.home_zone = str(act.get("start_zone") or "Central").strip()
                needs_cascade = True
                summaries.append(f"Set {t.name} morning start to {t.home_zone}.")
        elif kind == "update_settings":
            ensure_snap()
            for k in ("work_start", "work_end", "break_buffer"):
                if act.get(k) is not None:
                    row = _sc(db.query(AppSetting), AppSetting, company_id).filter(AppSetting.key == k).first()
                    if row:
                        row.value = str(int(act[k]))
                    else:
                        db.add(AppSetting(company_id=company_id, key=k, value=str(int(act[k]))))
            needs_cascade = True
            summaries.append("Updated workday hours / break buffer.")
        elif kind == "rebalance":
            res = rebalance_schedule(db, target_date, reason="AI Dispatch rebalance", company_id=company_id)
            summaries.append(res["summary"])

    if low_level_snap is not None:
        db.flush()
        if needs_cascade:
            for t in _sc(db.query(Team), Team, company_id).filter(Team.active.is_(True)).all():
                _cascade_team_times(db, t, target_date, optimize_route=True)
        db.add(EventLog(company_id=company_id, event_type="ai_dispatch", description=" | ".join(summaries) or "AI schedule update", details=low_level_snap))
        db.commit()

    return {
        "ok": True,
        "mode": mode,
        "summary": " | ".join(summaries),
        "actions_taken": parsed,
        "warnings": get_warnings(db, target_date, company_id=company_id),
    }


async def run_location_cleanup(db: Session, company_id: int | None = None) -> dict:
    """
    Use Gemini (if configured) + deterministic rules to clean up Zones/Locations:
    - Fixes obvious typos (e.g. 'Thornhil' -> 'Thornhill', 'Vaughn' -> 'Vaughan')
    - Flags/moves accidental street addresses (e.g. '142 Oakwood Ave') out of Zone names
    - Merges duplicate casing/whitespace zones across Zones, Teams, Clients, and Jobs.
    """
    from app.scheduler import geocode_place

    zones = _sc(db.query(Zone), Zone, company_id).order_by(Zone.id.asc()).all()
    zone_names = [z.name for z in zones]
    if not zone_names:
        return {"ok": True, "changes": 0, "summary": "No locations to clean up."}

    mapping: dict[str, str] = {}
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    if gemini_key:
        try:
            prompt = (
                "Clean up these gardening company service area / city names. "
                "Fix spelling typos (e.g. Thornhil -> Thornhill, Vaughn -> Vaughan, North Yrok -> North York), "
                "standardize capitalization, merge duplicates, and if an entry is actually a street address "
                "(starts with a house number like '142 Oak St'), map it to 'REMOVE_ADDRESS' or the city name if obvious.\n"
                f"Input list: {json.dumps(zone_names)}\n"
                "Return ONLY a JSON object mapping each original string to its cleaned string."
            )
            async with httpx.AsyncClient(timeout=15.0) as client:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
                resp = await client.post(
                    url,
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"responseMimeType": "application/json"},
                    },
                )
                if resp.status_code == 200:
                    raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    parsed_map = json.loads(raw)
                    if isinstance(parsed_map, dict):
                        mapping = {str(k): str(v).strip() for k, v in parsed_map.items()}
        except Exception:
            mapping = {}

    # Deterministic fallback / safety cleanup
    common_typos = {
        "thornhil": "Thornhill",
        "vaughn": "Vaughan",
        "vaugham": "Vaughan",
        "north yrok": "North York",
        "downton": "Downtown",
        "richmond hil": "Richmond Hill",
        "markam": "Markham",
    }
    for zn in zone_names:
        if zn not in mapping:
            low = " ".join(zn.strip().split()).lower()
            if re.match(r"^\d+\s+", low):
                mapping[zn] = "REMOVE_ADDRESS"
            elif low in common_typos:
                mapping[zn] = common_typos[low]
            else:
                mapping[zn] = " ".join(zn.strip().split()).title()

    changes = 0
    for old_name, new_name in mapping.items():
        if old_name == new_name:
            continue
        changes += 1
        target = "Central" if new_name == "REMOVE_ADDRESS" or not new_name else new_name
        for t in _sc(db.query(Team), Team, company_id).filter(Team.home_zone == old_name).all():
            t.home_zone = target
        for c in _sc(db.query(Client), Client, company_id).filter(Client.zone == old_name).all():
            if new_name == "REMOVE_ADDRESS" and (not c.address or c.address == "TBD"):
                c.address = old_name
            c.zone = target
        for j in _sc(db.query(Job), Job, company_id).filter(Job.zone == old_name).all():
            if new_name == "REMOVE_ADDRESS" and (not j.address or j.address == "TBD"):
                j.address = old_name
            j.zone = target

        old_z = _sc(db.query(Zone), Zone, company_id).filter(Zone.name == old_name).first()
        if new_name == "REMOVE_ADDRESS":
            if old_z:
                db.delete(old_z)
        else:
            existing_target = _sc(db.query(Zone), Zone, company_id).filter(Zone.name == target).first()
            if existing_target and old_z and existing_target.id != old_z.id:
                db.delete(old_z)
            elif old_z:
                old_z.name = target
                zc = geocode_place(target)
                if zc:
                    old_z.lat, old_z.lng = zc

    db.add(EventLog(company_id=company_id, event_type="cleanup", description=f"Cleaned up locations ({changes} update(s))."))
    db.commit()
    return {"ok": True, "changes": changes, "summary": f"Cleaned up locations ({changes} fix(es) applied)."}
