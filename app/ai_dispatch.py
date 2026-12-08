from __future__ import annotations

import json
import os
import re
import httpx
from sqlalchemy.orm import Session

from app.models import Job, Team, Vehicle, Worker, Zone
from app.scheduler import (
    create_job_with_recurrence,
    handle_rain_out,
    handle_sick_call,
    handle_team_delay,
    handle_vehicle_issue,
    handle_vehicle_restriction,
    rebalance_schedule,
    undo_last_change,
)


def _build_context(db: Session) -> dict:
    return {
        "zones": [z.name for z in db.query(Zone).all()],
        "workers": [{"id": w.id, "name": w.name, "status": w.status, "team_id": w.team_id} for w in db.query(Worker).all()],
        "teams": [{"id": t.id, "name": t.name, "home_zone": t.home_zone, "delay_minutes": t.delay_minutes} for t in db.query(Team).all()],
        "vehicles": [{"id": v.id, "name": v.name, "type": v.vehicle_type, "equipment": v.equipment, "status": v.status} for v in db.query(Vehicle).all()],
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


def _fallback_parse(text: str, ctx: dict) -> tuple[list[dict], str | None]:
    """Deterministic natural-language parser so dispatch works even without an LLM API key."""
    lower = text.lower()
    actions: list[dict] = []

    if any(k in lower for k in ["undo", "revert", "go back"]):
        return [{"action": "undo"}], None

    if any(k in lower for k in ["rain out", "rain-out", "rained out", "rainout"]):
        return [{"action": "rain_out"}], None

    # 1. Check for sick / out / absent worker
    if any(k in lower for k in ["sick", "called in", "out today", "absent", "can't make it", "cant make it"]):
        matched, ambiguous = _match_workers(lower, ctx["workers"])
        if ambiguous:
            return [], f"Multiple workers match that first name ({', '.join(ambiguous)}). Please use their full name."
        for w in matched:
            actions.append({"action": "sick_call", "worker_id": w["id"]})

    # 2. Check for worker returning active
    if any(k in lower for k in ["is back", "came in", "available again"]):
        matched, ambiguous = _match_workers(lower, ctx["workers"])
        if ambiguous:
            return [], f"Multiple workers match that first name ({', '.join(ambiguous)}). Please use their full name."
        for w in matched:
            actions.append({"action": "worker_active", "worker_id": w["id"]})

    # 3. Check for team delay
    if any(k in lower for k in ["behind", "late", "delay", "stuck in traffic", "running"]):
        m = re.search(r"(\d+)\s*(?:min|minute|minutes|m\b)", lower)
        mins = int(m.group(1)) if m else 30
        if "hour" in lower and not m:
            mins = 60
        for t in ctx["teams"]:
            short = t["name"].lower().replace("team ", "")
            if t["name"].lower() in lower or re.search(rf"\b{re.escape(short)}\b", lower):
                actions.append({"action": "team_delay", "team_id": t["id"], "delay_minutes": mins})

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
        for v in ctx["vehicles"]:
            short_v = v["name"].split("(")[0].strip().lower()
            if v["name"].lower() in lower or short_v in lower:
                actions.append({"action": "vehicle_issue", "vehicle_id": v["id"], "status": "maintenance"})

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

        jtype = "mowing"
        for jt in ["mowing", "hedging", "tree_work", "planting", "pruning", "weeding", "cleanup"]:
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


async def _llm_parse(text: str, ctx: dict) -> list[dict] | None:
    """Use Gemini or OpenAI if an API key is configured; return None to fall back."""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not gemini_key and not openai_key:
        return None

    system_prompt = (
        "You are an AI dispatcher for a gardening company. Convert the user's message into a JSON array of actions.\n"
        "Allowed actions:\n"
        '- {"action": "sick_call", "worker_id": <int>}\n'
        '- {"action": "worker_active", "worker_id": <int>}\n'
        '- {"action": "team_delay", "team_id": <int>, "delay_minutes": <int>}\n'
        '- {"action": "vehicle_issue", "vehicle_id": <int>, "status": "maintenance"}\n'
        '- {"action": "vehicle_restrict", "vehicle_id": <int>, "remove_equipment": ["mower_trailer"], "restrict_tag": "no_wheeled", "reason": <str>}  (use when a truck can still drive for hand-tool/hedging jobs, e.g. broken tailgate/door, but cannot haul mowers or wheeled gear)\n'
        '- {"action": "add_job", "client_name": <str>, "address": <str>, "zone": <str>, "job_type": <str>, "duration_minutes": <int>, "required_workers": <int>, "required_vehicle_type": "any"|"truck"|"van", "required_equipment": <str>, "required_skill": <str>, "recurrence": "none"|"weekly"|"biweekly"|"monthly"|"yearly", "building_type": <str>, "access_code": <str>, "client_present": <str>, "notes": <str>, "priority": "normal"|"high"|"vip"}\n'
        '- {"action": "rain_out"}\n'
        '- {"action": "undo"}\n'
        '- {"action": "rebalance"}\n'
        f"Current state: {json.dumps(ctx)}\n"
        "Respond ONLY with a valid JSON array."
    )

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            if gemini_key:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={gemini_key}"
                payload = {
                    "contents": [{"parts": [{"text": f"{system_prompt}\n\nUser: {text}"}]}],
                    "generationConfig": {"responseMimeType": "application/json"},
                }
                resp = await client.post(url, json=payload)
                resp.raise_for_status()
                raw = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(raw)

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
                raw = re.sub(r"^```json\s*|\s*```$", "", raw)
                return json.loads(raw)
    except Exception:
        return None

    return None


async def process_dispatch_command(db: Session, text: str, target_date: str) -> dict:
    """Parse a natural-language dispatch command and execute the corresponding schedule updates."""
    ctx = _build_context(db)
    parsed = await _llm_parse(text, ctx)
    mode = "llm"
    clarification = None
    if parsed is None:
        parsed, clarification = _fallback_parse(text, ctx)
        mode = "smart_parser"

    if clarification:
        return {
            "ok": False,
            "mode": mode,
            "summary": clarification,
            "actions_taken": [],
        }

    if not parsed:
        return {
            "ok": False,
            "mode": mode,
            "summary": "I couldn't match a specific worker, team, vehicle, or job in that message. Try naming the person (e.g. 'Carlos is sick'), team ('Team Alpha is 30 min late'), vehicle ('Truck 2 is in the shop'), or 'rain out today'.",
            "actions_taken": [],
        }

    summaries: list[str] = []
    for act in parsed:
        kind = act.get("action")
        if kind == "undo":
            res = undo_last_change(db)
            summaries.append(res["summary"])
        elif kind == "rain_out":
            res = handle_rain_out(db, target_date)
            summaries.append(res["summary"])
        elif kind == "sick_call" and act.get("worker_id"):
            res = handle_sick_call(db, int(act["worker_id"]), target_date)
            summaries.append(res["summary"])
        elif kind == "worker_active" and act.get("worker_id"):
            w = db.query(Worker).filter(Worker.id == int(act["worker_id"])).first()
            if w:
                w.status = "active"
                db.commit()
                summaries.append(f"Marked {w.name} as active.")
        elif kind == "team_delay" and act.get("team_id"):
            res = handle_team_delay(db, int(act["team_id"]), int(act.get("delay_minutes", 30)), target_date)
            summaries.append(res["summary"])
        elif kind == "vehicle_issue" and act.get("vehicle_id"):
            res = handle_vehicle_issue(db, int(act["vehicle_id"]), target_date, act.get("status", "maintenance"))
            summaries.append(res["summary"])
        elif kind == "vehicle_restrict" and act.get("vehicle_id"):
            res = handle_vehicle_restriction(
                db,
                int(act["vehicle_id"]),
                target_date,
                remove_equipment=act.get("remove_equipment", ["mower_trailer"]),
                restrict_tag=act.get("restrict_tag", "no_wheeled"),
                reason=act.get("reason", "Cargo/tailgate restriction"),
            )
            summaries.append(res["summary"])
        elif kind == "add_job":
            zname = (act.get("zone") or "Central").strip()
            if zname and not db.query(Zone).filter(Zone.name == zname).first():
                db.add(Zone(name=zname))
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
            )
            summaries.append(f"Added job for {act.get('client_name', 'New Client')} ({res['occurrences']} occurrence(s)). {res['summary']}")
        elif kind == "rebalance":
            res = rebalance_schedule(db, target_date, reason="AI Dispatch rebalance")
            summaries.append(res["summary"])

    return {
        "ok": True,
        "mode": mode,
        "summary": " | ".join(summaries),
        "actions_taken": parsed,
    }
