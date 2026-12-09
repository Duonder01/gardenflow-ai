from __future__ import annotations

import calendar
import json
import math
from datetime import date, timedelta
import httpx
from sqlalchemy.orm import Session
from app.industries import get_industry_profile
from app.models import AppSetting, EventLog, Job, Team, Vehicle, Worker, WorkerAvailability, Zone

WORK_START = 8 * 60            # Default 8:00 AM (480)
WORK_END = 17 * 60             # Default 5:00 PM (1020)
DAILY_BREAK_BUFFER = 30 + 15 + 15  # Default 60m flex buffer
EFFECTIVE_WORK_END = WORK_END - DAILY_BREAK_BUFFER  # Default 4:00 PM (960)


def _sc(q, model, company_id: int | None):
    return q.filter(model.company_id == company_id) if company_id is not None else q


def get_schedule_settings(db: Session, company_id: int | None = None) -> tuple[int, int, int, int]:
    """Return (work_start, work_end, break_buffer, effective_work_end) from DB AppSetting or defaults."""
    q = _sc(db.query(AppSetting), AppSetting, company_id)
    rows = {
        r.key: r.value
        for r in q.filter(
            AppSetting.key.in_(["work_start", "work_end", "break_buffer"])
        ).all()
    }
    ws = int(rows["work_start"]) if rows.get("work_start") else WORK_START
    we = int(rows["work_end"]) if rows.get("work_end") else WORK_END
    bb = int(rows["break_buffer"]) if rows.get("break_buffer") else DAILY_BREAK_BUFFER
    return ws, we, bb, max(ws + 60, we - bb)
TRAVEL_SAME_ZONE = 12          # minutes
TRAVEL_DIFF_ZONE = 25          # fallback minutes for unknown zones

# Approximate (x, y) coordinates in minutes-of-driving for realistic closer-first routing
ZONE_COORDS: dict[str, tuple[int, int]] = {
    "central": (0, 0),
    "downtown": (2, 1),
    "oakwood": (-8, 6),
    "riverside": (10, -4),
    "maple grove": (-12, -10),
}

PRIORITY_RANK = {"vip": 3, "high": 2, "normal": 1}

JOB_GEAR_MAP: dict[str, list[str]] = {
    "mowing": ["Commercial Mowers", "String Trimmers", "Leaf Blower"],
    "hedging": ["Hedge Trimmers", "Cleanup Tarps", "Step Ladder"],
    "tree_work": ["Chainsaws", "Pole Saw", "Climbing/Safety Gear"],
    "planting": ["Shovels & Trowels", "Watering Cans", "Mulch/Soil"],
    "pruning": ["Hand Pruners", "Loppers", "Debris Bags"],
    "weeding": ["Weeding Tools", "Green-Waste Bags", "Knee Pads"],
    "cleanup": ["Rakes", "Tarps", "Debris Bins"],
}


def get_team_packing_list(jobs: list[Job], industry: str = "landscaping") -> list[str]:
    """Build a deduplicated morning vehicle packing checklist from a team's assigned jobs and industry."""
    gear_map = get_industry_profile(industry).get("gear_map", JOB_GEAR_MAP)
    items: list[str] = []
    seen: set[str] = set()

    def add_item(label: str) -> None:
        key = label.strip().lower()
        if key and key not in seen:
            seen.add(key)
            items.append(label.strip())

    for j in jobs:
        if j.status == "completed":
            continue
        if j.required_equipment:
            for eq in j.required_equipment.split(","):
                add_item(eq.replace("_", " ").title())
        jtype = (j.job_type or "").strip().lower()
        if jtype in gear_map:
            for gear in gear_map[jtype]:
                add_item(gear)
        elif jtype in JOB_GEAR_MAP:
            for gear in JOB_GEAR_MAP[jtype]:
                add_item(gear)
        elif jtype:
            add_item(f"Gear for: {j.job_type}")
    return items


_GEOCODE_CACHE: dict[str, tuple[float, float] | None] = {}


_GENERIC_ZONES = {
    "tbd", "central", "central (yard)", "main yard", "yard", "shop",
    "downtown", "uptown", "midtown", "north", "south", "east", "west",
    "northside", "southside", "eastside", "westside",
}


def geocode_place(query: str) -> tuple[float, float] | None:
    """Resolve a real-world city, neighborhood, or address (e.g. Thornhill, Vaughan, North York) to (lat, lng)."""
    q = (query or "").strip()
    if not q or q.lower() in _GENERIC_ZONES:
        return None
    key = q.lower()
    if key in _GEOCODE_CACHE:
        return _GEOCODE_CACHE[key]
    try:
        resp = httpx.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": q, "format": "json", "limit": 1},
            headers={"User-Agent": "GardenFlowDispatch/1.0"},
            timeout=2.5,
        )
        if resp.status_code == 200:
            data = resp.json()
            if data:
                coords = (float(data[0]["lat"]), float(data[0]["lon"]))
                _GEOCODE_CACHE[key] = coords
                return coords
    except Exception:
        pass
    _GEOCODE_CACHE[key] = None
    return None


def haversine_miles(c1: tuple[float, float], c2: tuple[float, float]) -> float:
    lat1, lon1 = map(math.radians, c1)
    lat2, lon2 = map(math.radians, c2)
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(a))


def travel_minutes(
    zone_a: str | None,
    zone_b: str | None,
    coords_a: tuple[float, float] | None = None,
    coords_b: tuple[float, float] | None = None,
) -> int:
    """Estimate drive time using real coordinates when available, falling back to zone names."""
    if coords_a and coords_b:
        miles = haversine_miles(coords_a, coords_b)
        return max(6, min(60, int(round(5 + miles * 2.4))))

    za = (zone_a or "central").strip().lower()
    zb = (zone_b or "central").strip().lower()
    if za == zb:
        return TRAVEL_SAME_ZONE
    ca = ZONE_COORDS.get(za)
    cb = ZONE_COORDS.get(zb)
    if ca and cb:
        dist = ((ca[0] - cb[0]) ** 2 + (ca[1] - cb[1]) ** 2) ** 0.5
        return max(15, min(40, int(round(12 + dist * 1.1))))
    return TRAVEL_DIFF_ZONE


def fmt_time(minutes: int | None) -> str:
    if minutes is None:
        return "Unscheduled"
    h = (minutes // 60) % 24
    m = minutes % 60
    ampm = "AM" if h < 12 else "PM"
    h12 = h if 1 <= h <= 12 else (12 if h == 0 else h - 12)
    return f"{h12}:{m:02d} {ampm}"


def active_workers(team: Team) -> list[Worker]:
    return [w for w in team.workers if w.status == "active"]


def worker_available_for_window(
    db: Session,
    worker: Worker,
    target_date: str,
    start_min: int | None = None,
    end_min: int | None = None,
) -> bool:
    """Check if a worker is active and within any date-specific availability window."""
    if worker.status != "active":
        return False
    avail = (
        db.query(WorkerAvailability)
        .filter(WorkerAvailability.worker_id == worker.id, WorkerAvailability.date == target_date)
        .first()
    )
    if not avail:
        return True
    if avail.available_from is not None and start_min is not None and start_min < avail.available_from:
        return False
    if avail.available_until is not None and end_min is not None and end_min > avail.available_until:
        return False
    if avail.available_until is not None and avail.available_from is not None and avail.available_until <= avail.available_from:
        return False
    return True


def has_driver(team: Team) -> bool:
    return any(w.can_drive for w in active_workers(team))


def vehicle_matches(team: Team, required_type: str) -> bool:
    v = team.vehicle
    if not v or v.status != "available":
        return False
    req = (required_type or "any").strip().lower()
    if req == "any":
        return True
    vtype = (v.vehicle_type or "").strip().lower()
    if req == "truck":
        return vtype in ("truck", "truck_trailer", "dump_truck")
    if req == "trailer":
        return vtype in ("trailer", "truck_trailer")
    return vtype == req


def has_equipment(team: Team, required_equipment: str) -> bool:
    v = team.vehicle
    if not v or v.status != "available":
        return False
    eq_set = {e.strip().lower() for e in (v.equipment or "").split(",") if e.strip()}
    if not required_equipment:
        return True
    return required_equipment.strip().lower() in eq_set


def vehicle_allows_job(team: Team, job: Job) -> tuple[bool, str]:
    """Check vehicle restriction tags like no_wheeled against job_type."""
    v = team.vehicle
    if not v:
        return False, "No vehicle"
    eq_set = {e.strip().lower() for e in (v.equipment or "").split(",") if e.strip()}
    if "no_wheeled" in eq_set and ((job.job_type or "").lower() == "mowing" or (job.required_equipment or "").lower() == "mower_trailer"):
        return False, f"{v.name} cannot haul wheeled mowers right now"
    return True, "OK"


SKILL_AFFINITIES: dict[str, list[str]] = {
    # Landscaping
    "mowing": ["cleanup", "weeding", "hedging", "general"],
    "hedging": ["pruning", "tree_work", "mowing", "cleanup"],
    "pruning": ["hedging", "tree_work", "planting"],
    "tree_work": ["pruning", "hedging", "cleanup"],
    "planting": ["weeding", "pruning", "cleanup"],
    "weeding": ["planting", "mowing", "cleanup"],
    "cleanup": ["mowing", "weeding", "hedging"],
    # HVAC / Plumbing / Electrical
    "diagnostic": ["maintenance", "emergency", "installation", "service_call"],
    "maintenance": ["diagnostic", "service_call", "installation", "inspection"],
    "installation": ["maintenance", "diagnostic", "service_call"],
    "emergency": ["diagnostic", "maintenance", "service_call"],
    # Cleaning
    "standard_clean": ["commercial_clean", "deep_clean", "move_out"],
    "deep_clean": ["move_out", "standard_clean", "commercial_clean"],
    "move_out": ["deep_clean", "standard_clean"],
    "commercial_clean": ["standard_clean", "deep_clean"],
    "window_clean": ["standard_clean", "deep_clean"],
    # Pool & Spa
    "weekly_service": ["green_pool", "pool_opening", "filter_repair"],
    "filter_repair": ["pool_opening", "weekly_service", "green_pool"],
    "pool_opening": ["weekly_service", "filter_repair"],
    "green_pool": ["weekly_service", "filter_repair"],
    # Moving & Junk Removal
    "local_move": ["delivery", "packing", "junk_haul"],
    "junk_haul": ["local_move", "delivery"],
    "packing": ["local_move", "delivery"],
    "delivery": ["local_move", "packing"],
    # Generic
    "service_call": ["maintenance", "inspection", "diagnostic", "installation"],
    "inspection": ["service_call", "maintenance", "diagnostic"],
}


def _worker_skills(w: Worker) -> set[str]:
    return {s.strip().lower() for s in (w.skills or "").split(",") if s.strip()}


def assess_team_skill(workers: list[Worker], required_skill: str | None) -> tuple[str, int, str]:
    """Evaluate how well a crew's skills match required_skill: exact -> related -> general fallback."""
    if not required_skill or not required_skill.strip():
        return "exact", 0, "no specific skill required"
    req = required_skill.strip().lower()
    all_skills: set[str] = set()
    for w in workers:
        all_skills |= _worker_skills(w)

    if req in all_skills:
        return "exact", 0, f"exact skill '{req}'"

    related = SKILL_AFFINITIES.get(req, [])
    for cand in related:
        if cand in all_skills:
            return "related", 1200, f"closest skill '{cand}' for '{req}'"

    req_tokens = {t for t in req.replace("-", "_").split("_") if len(t) > 2}
    for s in sorted(all_skills):
        s_tokens = {t for t in s.replace("-", "_").split("_") if len(t) > 2}
        if (req_tokens & s_tokens) or req in s or s in req:
            return "related", 1200, f"closest skill '{s}' for '{req}'"

    if "general" in all_skills or "all" in all_skills or "lead" in all_skills:
        return "related", 1400, f"general/lead crew for '{req}'"

    return "general", 2400, f"no exact '{req}' specialist — general crew coverage"


def find_tomorrow_specialists(
    db: Session,
    required_skill: str | None,
    target_date: str,
    company_id: int | None = None,
) -> tuple[str, list[str]]:
    """Find workers with required_skill who are off/unavailable today but available tomorrow."""
    if not required_skill or not required_skill.strip():
        return "", []
    req = required_skill.strip().lower()
    try:
        tomorrow = (date.fromisoformat(target_date) + timedelta(days=1)).isoformat()
    except ValueError:
        return "", []

    workers = _sc(db.query(Worker), Worker, company_id).all()
    specialists: list[str] = []
    for w in workers:
        if req not in _worker_skills(w):
            continue
        # Only suggest if they aren't already an active available worker today
        avail_today = w.status == "active" and worker_available_for_window(db, w, target_date, None, None)
        if avail_today:
            continue
        # Check tomorrow's WorkerAvailability override (if any)
        tom_av = (
            db.query(WorkerAvailability)
            .filter(WorkerAvailability.worker_id == w.id, WorkerAvailability.date == tomorrow)
            .first()
        )
        if tom_av is not None:
            if tom_av.available_until is not None and tom_av.available_from is not None and tom_av.available_until <= tom_av.available_from:
                continue
            if tom_av.available_until is not None and tom_av.available_until <= 480:
                continue
        specialists.append(w.name)
    return tomorrow, specialists


def has_skill(team: Team, required_skill: str) -> bool:
    if not required_skill:
        return True
    match_level, _, _ = assess_team_skill(active_workers(team), required_skill)
    return match_level == "exact"


def can_team_do_job(
    team: Team,
    job: Job,
    db: Session | None = None,
    cand_start: int | None = None,
    allow_skill_fallback: bool = True,
) -> tuple[bool, str]:
    if not team.active:
        return False, "Team is inactive"
    if not team.vehicle or team.vehicle.status != "available":
        return False, "No available vehicle"
    if not vehicle_matches(team, job.required_vehicle_type):
        return False, f"Requires {job.required_vehicle_type}, team has {team.vehicle.vehicle_type}"
    ok_v, why_v = vehicle_allows_job(team, job)
    if not ok_v:
        return False, why_v
    workers = active_workers(team)
    if db is not None:
        s_min = cand_start if cand_start is not None else job.start_minute
        e_min = (s_min + job.duration_minutes) if s_min is not None else None
        workers = [w for w in workers if worker_available_for_window(db, w, job.scheduled_date, s_min, e_min)]
    if not any(w.can_drive for w in workers):
        return False, "No active driver available for this time"
    if len(workers) < job.required_workers:
        return False, f"Needs {job.required_workers} available workers, only {len(workers)} available"
    if job.required_skill and not allow_skill_fallback:
        match_level, _, _ = assess_team_skill(workers, job.required_skill)
        if match_level != "exact":
            return False, f"No available worker with skill: {job.required_skill}"
    return True, "OK"


def capture_snapshot(db: Session, target_date: str | None = None, company_id: int | None = None) -> str:
    """Serialize current schedule & fleet state for 1-click Undo (excluding old completed history)."""
    jobs_q = _sc(db.query(Job), Job, company_id)
    if target_date:
        jobs_q = jobs_q.filter((Job.scheduled_date == target_date) | (Job.status != "completed"))
    else:
        jobs_q = jobs_q.filter(Job.status != "completed")
    snap = {
        "vehicles": [
            {"id": v.id, "status": v.status}
            for v in _sc(db.query(Vehicle), Vehicle, company_id).all()
        ],
        "teams": [
            {"id": t.id, "vehicle_id": t.vehicle_id, "delay_minutes": t.delay_minutes, "active": t.active}
            for t in _sc(db.query(Team), Team, company_id).all()
        ],
        "workers": [
            {"id": w.id, "status": w.status, "team_id": w.team_id}
            for w in _sc(db.query(Worker), Worker, company_id).all()
        ],
        "jobs": [
            {
                "id": j.id,
                "scheduled_date": j.scheduled_date,
                "start_minute": j.start_minute,
                "assigned_team_id": j.assigned_team_id,
                "status": j.status,
            }
            for j in jobs_q.all()
        ],
    }
    return json.dumps(snap)


def undo_last_change(db: Session, company_id: int | None = None) -> dict:
    """Restore the most recent schedule snapshot stored in EventLog."""
    logs = _sc(db.query(EventLog), EventLog, company_id).order_by(EventLog.id.desc()).all()
    target_log = next((l for l in logs if l.details and l.details.startswith("{")), None)
    if not target_log:
        return {"ok": False, "summary": "Nothing to undo."}

    snap = json.loads(target_log.details)
    for v_data in snap.get("vehicles", []):
        v = _sc(db.query(Vehicle), Vehicle, company_id).filter(Vehicle.id == v_data["id"]).first()
        if v:
            v.status = v_data["status"]
    for t_data in snap.get("teams", []):
        t = _sc(db.query(Team), Team, company_id).filter(Team.id == t_data["id"]).first()
        if t:
            t.vehicle_id = t_data["vehicle_id"]
            t.delay_minutes = t_data["delay_minutes"]
            t.active = t_data["active"]
    for w_data in snap.get("workers", []):
        w = _sc(db.query(Worker), Worker, company_id).filter(Worker.id == w_data["id"]).first()
        if w:
            w.status = w_data["status"]
            w.team_id = w_data["team_id"]
    for j_data in snap.get("jobs", []):
        j = _sc(db.query(Job), Job, company_id).filter(Job.id == j_data["id"]).first()
        if j:
            j.scheduled_date = j_data["scheduled_date"]
            j.start_minute = j_data["start_minute"]
            j.assigned_team_id = j_data["assigned_team_id"]
            j.status = j_data["status"]

    undone_desc = target_log.description
    db.delete(target_log)
    db.add(EventLog(company_id=company_id, event_type="undo", description=f"Undid: {undone_desc}", details=""))
    db.commit()
    return {"ok": True, "summary": f"Undid last change: {undone_desc}"}


def _job_coords(job: Job) -> tuple[float, float] | None:
    if job.lat is not None and job.lng is not None:
        return (job.lat, job.lng)
    return None


def _zone_coords(db: Session, zone_name: str | None) -> tuple[float, float] | None:
    if not zone_name:
        return None
    z = db.query(Zone).filter(Zone.name == zone_name).first()
    if z and z.lat is not None and z.lng is not None:
        return (z.lat, z.lng)
    return None


def _order_team_jobs_by_route(db: Session, team: Team, jobs: list[Job]) -> list[Job]:
    """
    Order a team's non-completed jobs to minimize backtracking using real coordinates or zones:
    - Keeps completed/in-progress jobs in place.
    - Starts from the last fixed job's location (or team's morning start location).
    - Groups jobs in the same/closest location together before moving to the next area.
    """
    fixed = [j for j in jobs if j.status in ("completed", "in_progress")]
    remaining = [j for j in jobs if j.status not in ("completed", "in_progress")]
    if len(remaining) <= 1:
        return fixed + remaining

    current_zone = fixed[-1].zone if fixed else team.home_zone
    current_coords = _job_coords(fixed[-1]) if fixed else _zone_coords(db, team.home_zone)
    ordered: list[Job] = []

    while remaining:
        def score_job(j: Job) -> tuple[int, int, int, int]:
            j_coords = _job_coords(j)
            same_zone_penalty = 0 if (j.zone or "").lower() == (current_zone or "").lower() else 1
            drive = travel_minutes(current_zone, j.zone, current_coords, j_coords)
            win_rank = j.window_end if j.window_end is not None else 9999
            prio_rank = -PRIORITY_RANK.get(j.priority, 1)
            return (same_zone_penalty if not (current_coords and j_coords) else 0, drive, win_rank, prio_rank)

        best = min(remaining, key=score_job)
        remaining.remove(best)
        ordered.append(best)
        current_zone = best.zone
        current_coords = _job_coords(best) or _zone_coords(db, best.zone)

    return fixed + ordered


def _cascade_team_times(db: Session, team: Team, target_date: str, optimize_route: bool = False) -> int:
    """Recalculate non-overlapping start times for a team's jobs, respecting delay_minutes & windows."""
    jobs = (
        db.query(Job)
        .filter(Job.assigned_team_id == team.id, Job.scheduled_date == target_date)
        .order_by(Job.start_minute.asc().nullslast(), Job.id.asc())
        .all()
    )
    if optimize_route:
        jobs = _order_team_jobs_by_route(db, team, jobs)

    work_start, _, _, _ = get_schedule_settings(db, company_id=team.company_id)
    cursor = work_start + (team.delay_minutes or 0)
    last_zone = team.home_zone
    last_coords = _zone_coords(db, team.home_zone)

    for idx, job in enumerate(jobs):
        if job.status == "completed":
            end = (job.start_minute or cursor) + job.duration_minutes
            cursor = max(cursor, end)
            last_zone = job.zone
            last_coords = _job_coords(job) or _zone_coords(db, job.zone)
            continue

        j_coords = _job_coords(job) or _zone_coords(db, job.zone)
        if idx == 0 and (job.zone or "").lower() == (last_zone or "").lower() and not (last_coords and j_coords):
            travel = 0
        else:
            travel = travel_minutes(last_zone, job.zone, last_coords, j_coords)
        start = max(cursor + travel, work_start + (team.delay_minutes or 0))
        if job.window_start is not None:
            start = max(start, job.window_start)
        job.start_minute = start
        if team.delay_minutes and team.delay_minutes > 0 and job.status == "scheduled":
            job.status = "delayed"
        elif (not team.delay_minutes or team.delay_minutes == 0) and job.status == "delayed":
            job.status = "scheduled"
        cursor = start + job.duration_minutes
        last_zone = job.zone
        last_coords = j_coords

    return cursor


def get_warnings(db: Session, target_date: str, company_id: int | None = None) -> list[dict]:
    """Return actionable alerts for missing drivers, seat capacity, vehicle issues, windows, overtime, and unassigned jobs."""
    warnings: list[dict] = []
    work_start, work_end, break_buf, eff_end = get_schedule_settings(db, company_id=company_id)
    teams = _sc(db.query(Team), Team, company_id).filter(Team.active.is_(True)).all()

    for team in teams:
        workers = active_workers(team)
        if not team.vehicle or team.vehicle.status != "available":
            vname = team.vehicle.name if team.vehicle else "None"
            warnings.append({
                "level": "critical",
                "team_id": team.id,
                "message": f"{team.name} has no available vehicle (current: {vname}).",
            })
        elif team.vehicle.capacity > 0 and len(workers) > team.vehicle.capacity:
            warnings.append({
                "level": "critical",
                "team_id": team.id,
                "message": f"{team.name} has {len(workers)} active workers, but {team.vehicle.name} only seats {team.vehicle.capacity}!",
            })

        if not has_driver(team):
            warnings.append({
                "level": "critical",
                "team_id": team.id,
                "message": f"{team.name} has no active driver!",
            })
        if len(workers) < 2:
            warnings.append({
                "level": "warning",
                "team_id": team.id,
                "message": f"{team.name} is down to {len(workers)} active worker(s).",
            })
        if team.delay_minutes and team.delay_minutes > 0:
            warnings.append({
                "level": "warning",
                "team_id": team.id,
                "message": f"{team.name} is running {team.delay_minutes} min behind schedule.",
            })

        team_jobs = [
            j for j in team.jobs
            if j.scheduled_date == target_date and j.status != "completed"
        ]
        if team_jobs:
            last_job = max(team_jobs, key=lambda j: (j.start_minute or 0) + j.duration_minutes)
            end_min = (last_job.start_minute or work_start) + last_job.duration_minutes
            if end_min > work_end:
                over = end_min - work_end
                warnings.append({
                    "level": "warning",
                    "team_id": team.id,
                    "message": f"{team.name} is projected to finish at {fmt_time(end_min)} (+{over}m past {fmt_time(work_end)}, no room for {break_buf}m lunch/breaks).",
                })
            elif end_min > eff_end:
                left = work_end - end_min
                warnings.append({
                    "level": "warning",
                    "team_id": team.id,
                    "message": f"{team.name} finishes jobs at {fmt_time(end_min)} — only {left}m left before {fmt_time(work_end)} (needs {break_buf}m for 30m lunch + two 15m breaks).",
                })

    jobs = _sc(db.query(Job), Job, company_id).filter(Job.scheduled_date == target_date).all()
    for job in jobs:
        if job.status == "unassigned" or job.assigned_team_id is None:
            tom_date, tom_specs = find_tomorrow_specialists(db, job.required_skill, target_date, company_id=company_id)
            spec_note = f" Specialist {', '.join(tom_specs)} is available tomorrow ({tom_date}) if client approves rescheduling." if tom_specs else ""
            warnings.append({
                "level": "critical",
                "job_id": job.id,
                "message": f"Unassigned job: {job.client_name} ({job.job_type}, needs {job.required_workers} workers, vehicle: {job.required_vehicle_type}).{spec_note}",
            })
        elif job.team:
            ok, reason = can_team_do_job(job.team, job, db=db)
            if not ok:
                warnings.append({
                    "level": "critical",
                    "job_id": job.id,
                    "message": f"{job.client_name} assigned to {job.team.name} cannot proceed: {reason}.",
                })
            elif job.required_skill and job.status != "completed":
                match_level, _, detail = assess_team_skill(active_workers(job.team), job.required_skill)
                if match_level != "exact":
                    tom_date, tom_specs = find_tomorrow_specialists(db, job.required_skill, target_date, company_id=company_id)
                    spec_note = f" Note: {', '.join(tom_specs)} has '{job.required_skill}' and may be available tomorrow ({tom_date}) if the client is okay rescheduling." if tom_specs else ""
                    warnings.append({
                        "level": "warning",
                        "job_id": job.id,
                        "message": f"{job.client_name} on {job.team.name}: {detail}.{spec_note}",
                    })
            if job.team and job.window_end is not None and job.start_minute is not None and (job.start_minute + job.duration_minutes) > job.window_end and job.status != "completed":
                warnings.append({
                    "level": "warning",
                    "job_id": job.id,
                    "message": f"{job.client_name} misses client window (ends {fmt_time(job.start_minute + job.duration_minutes)}, window closes {fmt_time(job.window_end)}).",
                })

    return warnings


def rebalance_schedule(db: Session, target_date: str, reason: str = "Manual rebalance", snap: str | None = None, company_id: int | None = None) -> dict:
    """Re-evaluate non-completed jobs for target_date respecting crew, vehicle, equipment, skills, and time windows."""
    if snap is None:
        snap = capture_snapshot(db, target_date=target_date, company_id=company_id)

    teams = _sc(db.query(Team), Team, company_id).filter(Team.active.is_(True)).all()
    jobs = _sc(db.query(Job), Job, company_id).filter(Job.scheduled_date == target_date).all()

    moved: list[str] = []
    still_unassigned: list[str] = []

    for job in jobs:
        if job.status == "completed":
            continue
        if job.assigned_team_id is not None and job.team is not None:
            ok, why = can_team_do_job(job.team, job, db=db)
            if not ok:
                old_team = job.team.name
                job.assigned_team_id = None
                job.status = "unassigned"
                job.start_minute = None
                moved.append(f"Pulled {job.client_name} from {old_team} ({why})")

    db.flush()

    team_cursor: dict[int, int] = {}
    team_last_zone: dict[int, str] = {}
    for team in teams:
        end_cur = _cascade_team_times(db, team, target_date)
        team_cursor[team.id] = end_cur
        team_jobs = [
            j for j in db.query(Job)
            .filter(Job.assigned_team_id == team.id, Job.scheduled_date == target_date)
            .order_by(Job.start_minute.asc().nullslast())
            .all()
        ]
        team_last_zone[team.id] = team_jobs[-1].zone if team_jobs else team.home_zone

    unassigned_jobs = [
        j for j in _sc(db.query(Job), Job, company_id).filter(Job.scheduled_date == target_date).all()
        if j.status == "unassigned" or j.assigned_team_id is None
    ]
    unassigned_jobs.sort(
        key=lambda j: (
            -PRIORITY_RANK.get(j.priority, 1),
            0 if j.required_equipment else 1,
            0 if j.required_vehicle_type != "any" else 1,
            -j.required_workers,
        )
    )

    work_start, _, _, eff_end = get_schedule_settings(db, company_id=company_id)
    for job in unassigned_jobs:
        best_team: Team | None = None
        best_score = float("inf")
        best_start = work_start
        best_skill_info: tuple[str, int, str] = ("exact", 0, "")

        for team in teams:
            last_zone = team_last_zone.get(team.id, team.home_zone)
            has_existing = team_cursor[team.id] > work_start + (team.delay_minutes or 0)
            if not has_existing and (job.zone or "").lower() == (last_zone or "").lower():
                travel = 0
            else:
                travel = travel_minutes(last_zone, job.zone)
            cand_start = max(team_cursor[team.id] + travel, work_start + (team.delay_minutes or 0))
            if job.window_start is not None:
                cand_start = max(cand_start, job.window_start)
            ok, _ = can_team_do_job(team, job, db=db, cand_start=cand_start, allow_skill_fallback=True)
            if not ok:
                continue
            cand_end = cand_start + job.duration_minutes

            skill_match, skill_penalty, skill_detail = assess_team_skill(active_workers(team), job.required_skill)
            overtime_penalty = max(0, cand_end - eff_end) * 10
            window_penalty = max(0, cand_end - job.window_end) * 15 if job.window_end is not None else 0
            zone_penalty = 0 if job.zone == last_zone or job.zone == team.home_zone else 45
            score = cand_end + overtime_penalty + window_penalty + zone_penalty + skill_penalty

            if score < best_score:
                best_score = score
                best_team = team
                best_start = cand_start
                best_skill_info = (skill_match, skill_penalty, skill_detail)

        if best_team is not None:
            job.assigned_team_id = best_team.id
            job.start_minute = best_start
            job.status = "delayed" if (best_team.delay_minutes or 0) > 0 else "scheduled"
            team_cursor[best_team.id] = best_start + job.duration_minutes
            team_last_zone[best_team.id] = job.zone
            note = ""
            if best_skill_info[0] != "exact":
                note = f" ({best_skill_info[2]})"
                tom_date, tom_specs = find_tomorrow_specialists(db, job.required_skill, target_date, company_id=company_id)
                if tom_specs:
                    note += f" — or {', '.join(tom_specs)} is available tomorrow ({tom_date}) if client agrees"
            moved.append(f"Assigned {job.client_name} to {best_team.name} at {fmt_time(best_start)}{note}")
        else:
            job.status = "unassigned"
            job.start_minute = None
            still_unassigned.append(job.client_name)

    db.flush()
    for team in teams:
        _cascade_team_times(db, team, target_date, optimize_route=True)

    summary = "; ".join(moved) if moved else "All jobs already balanced."
    if still_unassigned:
        summary += f" Could not place: {', '.join(still_unassigned)}."

    db.add(EventLog(company_id=company_id, event_type="rebalance", description=f"{reason}: {summary}", details=snap))
    db.commit()

    return {
        "moved": moved,
        "unassigned": still_unassigned,
        "summary": summary,
        "warnings": get_warnings(db, target_date, company_id=company_id),
    }


def handle_sick_call(db: Session, worker_id: int, target_date: str, company_id: int | None = None) -> dict:
    """Mark a worker sick, pull in a floater or nearby spare worker if realistic, and rebalance affected jobs."""
    snap = capture_snapshot(db, target_date=target_date, company_id=company_id)
    worker = _sc(db.query(Worker), Worker, company_id).filter(Worker.id == worker_id).first()
    if not worker:
        raise ValueError("Worker not found")

    worker.status = "sick"
    actions = [f"Marked {worker.name} as sick."]
    affected_team = worker.team

    if affected_team:
        needs_driver = not has_driver(affected_team)
        floaters = (
            _sc(db.query(Worker), Worker, company_id)
            .filter(Worker.team_id.is_(None), Worker.status == "active")
            .all()
        )
        chosen_floater: Worker | None = None
        if floaters:
            if needs_driver:
                chosen_floater = next((f for f in floaters if f.can_drive), None)
            if not chosen_floater:
                chosen_floater = floaters[0]

        if chosen_floater:
            chosen_floater.team_id = affected_team.id
            actions.append(f"Assigned backup floater {chosen_floater.name} to {affected_team.name}.")
        else:
            aff_coords = _zone_coords(db, affected_team.home_zone)
            other_teams = _sc(db.query(Team), Team, company_id).filter(Team.active.is_(True), Team.id != affected_team.id).all()
            for donor in other_teams:
                donor_coords = _zone_coords(db, donor.home_zone)
                if travel_minutes(affected_team.home_zone, donor.home_zone, aff_coords, donor_coords) > 20:
                    continue
                donor_active = active_workers(donor)
                donor_jobs = [j for j in donor.jobs if j.scheduled_date == target_date and j.status != "completed"]
                min_needed = max([j.required_workers for j in donor_jobs], default=1)
                if len(donor_active) <= min_needed:
                    continue
                donor_drivers = [w for w in donor_active if w.can_drive]
                if needs_driver and len(donor_drivers) >= 2:
                    borrowed = donor_drivers[-1]
                elif not needs_driver:
                    non_d = [w for w in donor_active if not w.can_drive]
                    borrowed = non_d[-1] if non_d else (donor_drivers[-1] if len(donor_drivers) >= 2 else None)
                else:
                    borrowed = None
                if borrowed:
                    borrowed.team_id = affected_team.id
                    actions.append(f"Borrowed nearby worker {borrowed.name} from {donor.name} (kept {donor.name} staffed).")
                    break

    db.flush()
    rebal = rebalance_schedule(db, target_date, reason=f"Sick call ({worker.name})", snap=snap, company_id=company_id)
    actions.extend(rebal["moved"])

    return {
        "actions": actions,
        "summary": " ".join(actions),
        "warnings": rebal["warnings"],
    }


def handle_team_delay(db: Session, team_id: int, delay_minutes: int, target_date: str, company_id: int | None = None) -> dict:
    """Apply a delay to a team, cascade times, and offload overtime jobs if another team has capacity."""
    snap = capture_snapshot(db, target_date=target_date, company_id=company_id)
    team = _sc(db.query(Team), Team, company_id).filter(Team.id == team_id).first()
    if not team:
        raise ValueError("Team not found")

    team.delay_minutes = max(0, delay_minutes)
    _cascade_team_times(db, team, target_date)
    actions = [f"Set {team.name} delay to {team.delay_minutes} min."]

    team_jobs = (
        _sc(db.query(Job), Job, company_id)
        .filter(
            Job.assigned_team_id == team.id,
            Job.scheduled_date == target_date,
            Job.status != "completed",
        )
        .order_by(Job.start_minute.asc())
        .all()
    )
    _, _, _, eff_end = get_schedule_settings(db, company_id=company_id)
    overflow_jobs = [
        j for j in team_jobs
        if j.start_minute is not None and (j.start_minute + j.duration_minutes) > eff_end
    ]

    if overflow_jobs:
        for oj in overflow_jobs:
            oj.assigned_team_id = None
            oj.status = "unassigned"
            oj.start_minute = None
            actions.append(f"{oj.client_name} pushed past {fmt_time(eff_end)} (no room for breaks) — checking other teams.")
        db.flush()
        rebal = rebalance_schedule(db, target_date, reason=f"Delay overflow ({team.name} +{delay_minutes}m)", snap=snap, company_id=company_id)
        actions.extend(rebal["moved"])
    else:
        db.add(EventLog(company_id=company_id, event_type="delay", description=" ".join(actions), details=snap))
        db.commit()

    return {
        "actions": actions,
        "summary": " ".join(actions),
        "warnings": get_warnings(db, target_date, company_id=company_id),
    }


def handle_vehicle_issue(
    db: Session,
    vehicle_id: int,
    target_date: str,
    status: str = "maintenance",
    company_id: int | None = None,
    midday: bool = False,
) -> dict:
    """Mark a vehicle unavailable; avoid unrealistic mid-day vehicle teleportation and rebalance jobs to active crews."""
    snap = capture_snapshot(db, target_date=target_date, company_id=company_id)
    vehicle = _sc(db.query(Vehicle), Vehicle, company_id).filter(Vehicle.id == vehicle_id).first()
    if not vehicle:
        raise ValueError("Vehicle not found")

    vehicle.status = status
    actions = [f"Marked {vehicle.name} as {status}."]

    affected_team = vehicle.team
    if affected_team and status != "available":
        team_jobs_today = [
            j for j in affected_team.jobs
            if j.scheduled_date == target_date
        ]
        is_midday = midday or any(j.status == "completed" for j in team_jobs_today)

        all_vehicles = _sc(db.query(Vehicle), Vehicle, company_id).filter(Vehicle.status == "available").all()
        spare_vehicles = [v for v in all_vehicles if v.team is None]
        crew_count = len(active_workers(affected_team))
        fitting_spares = [v for v in spare_vehicles if v.capacity == 0 or v.capacity >= crew_count]
        spare = next((v for v in fitting_spares if v.vehicle_type == vehicle.vehicle_type), None)
        if not spare and fitting_spares:
            spare = fitting_spares[0]
        if not spare and spare_vehicles:
            spare = next((v for v in spare_vehicles if v.vehicle_type == vehicle.vehicle_type), spare_vehicles[0])

        if is_midday:
            # Realistic mid-day check: stranded crews cannot seamlessly teleport into a spare truck mid-route.
            affected_team.vehicle_id = None
            spare_note = f" (Spare {spare.name} is at the yard if you manually dispatch a replacement.)" if spare else ""
            actions.append(
                f"Mid-day breakdown: {affected_team.name} cannot seamlessly switch vehicles mid-route — "
                f"sidelining {affected_team.name} for the rest of the day and moving remaining jobs to active crews.{spare_note}"
            )
        elif spare:
            affected_team.vehicle_id = spare.id
            affected_team.delay_minutes = (affected_team.delay_minutes or 0) + 15
            actions.append(f"Swapped {affected_team.name} onto spare vehicle: {spare.name} (+15m tool-transfer buffer).")
        else:
            affected_team.vehicle_id = None
            actions.append(f"No spare vehicle available for {affected_team.name}.")

    db.flush()
    rebal = rebalance_schedule(db, target_date, reason=f"Vehicle update ({vehicle.name} -> {status})", snap=snap, company_id=company_id)
    actions.extend(rebal["moved"])

    return {
        "actions": actions,
        "summary": " ".join(actions),
        "warnings": rebal["warnings"],
    }


def handle_vehicle_restriction(
    db: Session,
    vehicle_id: int,
    target_date: str,
    remove_equipment: list[str] | None = None,
    restrict_tag: str = "no_wheeled",
    reason: str = "Tailgate / cargo restriction",
    company_id: int | None = None,
) -> dict:
    """Keep a vehicle driving for light/hand-tool jobs while removing unsafe equipment/wheeled cargo and reassigning affected jobs."""
    snap = capture_snapshot(db, target_date=target_date, company_id=company_id)
    vehicle = _sc(db.query(Vehicle), Vehicle, company_id).filter(Vehicle.id == vehicle_id).first()
    if not vehicle:
        raise ValueError("Vehicle not found")

    to_remove = {e.strip().lower() for e in (remove_equipment or ["mower_trailer"]) if e.strip()}
    current_eq = [e.strip() for e in (vehicle.equipment or "").split(",") if e.strip() and e.strip().lower() not in to_remove]
    if restrict_tag and restrict_tag.lower() not in {e.lower() for e in current_eq}:
        current_eq.append(restrict_tag)
    vehicle.equipment = ",".join(current_eq)

    db.flush()
    rebal = rebalance_schedule(db, target_date, reason=f"{vehicle.name} restricted ({reason})", snap=snap, company_id=company_id)
    summary = f"Restricted {vehicle.name} ({reason}; kept active for non-wheeled jobs). {rebal['summary']}"
    return {
        "actions": [summary],
        "summary": summary,
        "warnings": rebal["warnings"],
    }


def handle_rain_out(db: Session, from_date: str, to_date: str | None = None, company_id: int | None = None) -> dict:
    """Move all non-completed jobs from from_date to to_date (default: next day) and rebalance."""
    snap = capture_snapshot(db, target_date=from_date, company_id=company_id)
    if not to_date:
        to_date = (date.fromisoformat(from_date) + timedelta(days=1)).isoformat()

    jobs = (
        _sc(db.query(Job), Job, company_id)
        .filter(Job.scheduled_date == from_date, Job.status != "completed")
        .all()
    )
    if not jobs:
        return {"ok": False, "summary": f"No remaining jobs on {from_date} to move.", "to_date": to_date}

    for j in jobs:
        j.scheduled_date = to_date
        j.start_minute = None
        if j.status == "delayed":
            j.status = "scheduled"

    for t in _sc(db.query(Team), Team, company_id).all():
        t.delay_minutes = 0

    db.flush()
    rebal = rebalance_schedule(db, to_date, reason=f"Rain-out ({from_date} -> {to_date})", snap=snap, company_id=company_id)
    return {
        "ok": True,
        "moved_count": len(jobs),
        "to_date": to_date,
        "summary": f"Moved {len(jobs)} remaining job(s) from {from_date} to {to_date}. {rebal['summary']}",
        "warnings": rebal["warnings"],
    }


def _add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    year = d.year + m // 12
    month = m % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def create_job_with_recurrence(db: Session, job_data: dict, company_id: int | None = None) -> dict:
    """Create a job and, if recurrence is set, generate upcoming occurrences and auto-schedule them."""
    snap = capture_snapshot(db, target_date=job_data["scheduled_date"], company_id=company_id)
    base_date = date.fromisoformat(job_data["scheduled_date"])
    rec = (job_data.get("recurrence") or "none").lower()

    dates: list[str] = [base_date.isoformat()]
    if rec == "weekly":
        dates = [(base_date + timedelta(weeks=i)).isoformat() for i in range(8)]
    elif rec == "biweekly":
        dates = [(base_date + timedelta(weeks=2 * i)).isoformat() for i in range(6)]
    elif rec == "monthly":
        dates = [_add_months(base_date, i).isoformat() for i in range(6)]
    elif rec == "yearly":
        dates = [_add_months(base_date, 12 * i).isoformat() for i in range(2)]

    first_job = None
    for d_str in dates:
        j = Job(**{**job_data, "company_id": company_id, "scheduled_date": d_str, "status": "unassigned"})
        db.add(j)
        db.flush()
        if first_job is None:
            first_job = j

    db.commit()
    res = rebalance_schedule(db, dates[0], reason=f"New job ({job_data['client_name']})", snap=snap, company_id=company_id)
    for future_d in dates[1:]:
        rebalance_schedule(db, future_d, reason=f"Recurring ({rec}) {job_data['client_name']}", snap="", company_id=company_id)

    return {
        "job_id": first_job.id if first_job else None,
        "occurrences": len(dates),
        "recurrence": rec,
        **res,
    }


def auto_form_daily_teams(db: Session, target_date: str, company_id: int | None = None) -> dict:
    """
    Dynamically determine how many teams to run today based on:
    - Today's scheduled jobs (workload + required vehicle types)
    - Available passenger vehicles (capacity > 0)
    - Active drivers (can_drive=True) and active workers
    Activates Team 1..K (creating extra teams if needed) and deactivates unused teams for the day.
    """
    snap = capture_snapshot(db, target_date=target_date, company_id=company_id)
    avail_vehicles = [
        v for v in _sc(db.query(Vehicle), Vehicle, company_id).filter(Vehicle.status == "available").order_by(Vehicle.id.asc()).all()
        if (v.capacity or 0) > 0
    ]
    active_pool = _sc(db.query(Worker), Worker, company_id).filter(Worker.status == "active").order_by(Worker.id.asc()).all()
    drivers = [w for w in active_pool if w.can_drive]
    non_drivers = [w for w in active_pool if not w.can_drive]

    if not avail_vehicles or not drivers:
        return {"ok": False, "summary": "Need at least 1 available passenger vehicle and 1 active driver."}

    max_teams = min(len(avail_vehicles), len(drivers))
    jobs_today = _sc(db.query(Job), Job, company_id).filter(Job.scheduled_date == target_date, Job.status != "completed").all()

    if jobs_today:
        total_mins = sum(j.duration_minutes + 15 for j in jobs_today)
        needed_by_time = max(1, math.ceil(total_mins / 380))
        req_types = {j.required_vehicle_type for j in jobs_today if j.required_vehicle_type and j.required_vehicle_type != "any"}
        k = max(needed_by_time, min(len(req_types), max_teams))
        k = max(1, min(k, max_teams))
    else:
        k = max_teams

    req_v_types = [j.required_vehicle_type for j in jobs_today if j.required_vehicle_type != "any"]
    chosen_vehicles: list[Vehicle] = []
    remaining_v = list(avail_vehicles)
    for rt in req_v_types:
        if len(chosen_vehicles) >= k:
            break
        match = next((v for v in remaining_v if v.vehicle_type == rt), None)
        if match:
            chosen_vehicles.append(match)
            remaining_v.remove(match)
    while len(chosen_vehicles) < k and remaining_v:
        chosen_vehicles.append(remaining_v.pop(0))

    all_teams = _sc(db.query(Team), Team, company_id).order_by(Team.id.asc()).all()
    first_z = _sc(db.query(Zone), Zone, company_id).order_by(Zone.id.asc()).first()
    default_zone = first_z.name if first_z else "Central"
    while len(all_teams) < k:
        new_t = Team(company_id=company_id, name=f"Team {len(all_teams) + 1}", home_zone=default_zone, delay_minutes=0, active=True)
        db.add(new_t)
        db.flush()
        all_teams.append(new_t)

    for w in active_pool:
        w.team_id = None
    for idx, t in enumerate(all_teams):
        if idx < k:
            t.active = True
            t.vehicle_id = chosen_vehicles[idx].id
        else:
            t.active = False
            t.vehicle_id = None

    db.flush()
    active_teams = all_teams[:k]
    team_counts: dict[int, int] = {t.id: 0 for t in active_teams}

    for t in active_teams:
        if drivers:
            d = drivers.pop(0)
            d.team_id = t.id
            team_counts[t.id] += 1

    remaining = drivers + non_drivers
    while remaining:
        progressed = False
        for t in sorted(active_teams, key=lambda x: team_counts[x.id]):
            if not remaining:
                break
            cap = t.vehicle.capacity if t.vehicle else 5
            if team_counts[t.id] < cap:
                w = remaining.pop(0)
                w.team_id = t.id
                team_counts[t.id] += 1
                progressed = True
        if not progressed:
            break

    db.flush()
    rebal = rebalance_schedule(db, target_date, reason=f"Auto-formed {k} daily team(s)", snap=snap, company_id=company_id)
    return {
        "ok": True,
        "team_count": k,
        "summary": f"Formed {k} team(s) for today from {len(active_pool)} active workers. {rebal['summary']}",
        "warnings": rebal["warnings"],
    }
