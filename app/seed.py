from datetime import date
from sqlalchemy.orm import Session
from app.models import EventLog, Job, Team, Vehicle, Worker, Zone


def seed_demo_data(db: Session, target_date: str | None = None, company_id: int | None = None, industry: str = "landscaping") -> None:
    """Populate realistic sample company data tailored to the selected industry."""
    q = db.query(Team)
    if company_id is not None:
        q = q.filter(Team.company_id == company_id)
    if q.count() > 0:
        return

    today = target_date or date.today().isoformat()

    if industry != "landscaping":
        from app.industries import get_industry_profile
        prof = get_industry_profile(industry)
        for zname in ["Central", "North District", "South District"]:
            db.add(Zone(company_id=company_id, name=zname))
        db.flush()
        v1_cfg = prof["default_vehicles"][0]
        v2_cfg = prof["default_vehicles"][1] if len(prof["default_vehicles"]) > 1 else prof["default_vehicles"][0]
        v1 = Vehicle(company_id=company_id, name=v1_cfg["name"], vehicle_type=v1_cfg["type"], capacity=v1_cfg["cap"], equipment="", status="available")
        v2 = Vehicle(company_id=company_id, name=v2_cfg["name"], vehicle_type=v2_cfg["type"], capacity=v2_cfg["cap"], equipment="", status="available")
        db.add_all([v1, v2])
        db.flush()
        t1 = Team(company_id=company_id, name="Team 1", home_zone="Central", vehicle_id=v1.id, delay_minutes=0, active=True)
        t2 = Team(company_id=company_id, name="Team 2", home_zone="North District", vehicle_id=v2.id, delay_minutes=0, active=True)
        db.add_all([t1, t2])
        db.flush()
        sk = prof["default_skills"]
        for name, cd, tid in [("Alex Rivera", True, t1.id), ("Jordan Lee", False, t1.id), ("Sam Chen", True, t2.id), ("Taylor Brooks", False, t2.id)]:
            db.add(Worker(company_id=company_id, name=name, skills=sk, can_drive=cd, status="active", team_id=tid))
        jt1 = prof["job_types"][0]["value"]
        jt2 = prof["job_types"][1]["value"] if len(prof["job_types"]) > 1 else jt1
        db.add(Job(company_id=company_id, client_name="Sample Client A", address="100 Main St", zone="Central", job_type=jt1, duration_minutes=60, required_workers=1, required_vehicle_type="any", scheduled_date=today, start_minute=480, assigned_team_id=t1.id, status="scheduled"))
        db.add(Job(company_id=company_id, client_name="Sample Client B", address="240 Oak Ave", zone="North District", job_type=jt2, duration_minutes=90, required_workers=1, required_vehicle_type="any", scheduled_date=today, start_minute=480, assigned_team_id=t2.id, status="scheduled"))
        db.add(EventLog(company_id=company_id, event_type="seed", description=f"Initialized {prof['label']} sample schedule for {today}."))
        db.commit()
        return

    for zname in ["Central", "Oakwood", "Riverside", "Maple Grove", "Downtown"]:
        zq = db.query(Zone).filter(Zone.name == zname)
        if company_id is not None:
            zq = zq.filter(Zone.company_id == company_id)
        if not zq.first():
            db.add(Zone(company_id=company_id, name=zname))
    db.flush()

    vehicles = [
        Vehicle(company_id=company_id, name="Truck 1 (F-250 + Trailer)", vehicle_type="truck", capacity=5, equipment="mower_trailer,hedgers", status="available"),
        Vehicle(company_id=company_id, name="Truck 2 (F-250 + Trailer)", vehicle_type="truck", capacity=5, equipment="mower_trailer,blower", status="available"),
        Vehicle(company_id=company_id, name="Truck 3 (Dump Truck)", vehicle_type="truck", capacity=5, equipment="chipper,chainsaw,trailer", status="available"),
        Vehicle(company_id=company_id, name="Van 1 (Sprinter)", vehicle_type="van", capacity=5, equipment="hand_tools,pruners,edgers", status="available"),
        Vehicle(company_id=company_id, name="Truck 4 (Spare Pickup)", vehicle_type="truck", capacity=4, equipment="standard,mower_trailer", status="available"),
    ]
    db.add_all(vehicles)
    db.flush()

    teams = [
        Team(company_id=company_id, name="Team Alpha", home_zone="Oakwood", vehicle_id=vehicles[0].id, delay_minutes=0, active=True),
        Team(company_id=company_id, name="Team Bravo", home_zone="Riverside", vehicle_id=vehicles[1].id, delay_minutes=0, active=True),
        Team(company_id=company_id, name="Team Charlie", home_zone="Maple Grove", vehicle_id=vehicles[2].id, delay_minutes=0, active=True),
        Team(company_id=company_id, name="Team Delta", home_zone="Downtown", vehicle_id=vehicles[3].id, delay_minutes=0, active=True),
    ]
    db.add_all(teams)
    db.flush()

    workers_data = [
        # Team Alpha (5)
        ("Carlos Mendez", "mowing,hedging,crew_lead", True, teams[0].id),
        ("Jake Miller", "mowing,edging", True, teams[0].id),
        ("Luis Gomez", "mowing,weeding", False, teams[0].id),
        ("Samir Patel", "hedging,mulching", False, teams[0].id),
        ("Toby Reed", "mowing,cleanup", False, teams[0].id),
        # Team Bravo (4)
        ("Marcus Johnson", "mowing,irrigation,crew_lead", True, teams[1].id),
        ("Elena Rostova", "planting,hedging", True, teams[1].id),
        ("Diego Silva", "mowing,edging", False, teams[1].id),
        ("Noah Brooks", "mowing,cleanup", False, teams[1].id),
        # Team Charlie (4)
        ("Hector Vargas", "tree_work,chipper,crew_lead", True, teams[2].id),
        ("Liam O'Connor", "tree_work,hedging", True, teams[2].id),
        ("Kevin Tran", "cleanup,mulching", False, teams[2].id),
        ("Andre Davis", "mowing,tree_work", False, teams[2].id),
        # Team Delta (4 - Van crew, detail & garden beds)
        ("Sofia Morales", "planting,pruning,crew_lead", True, teams[3].id),
        ("Chloe Kim", "pruning,weeding", True, teams[3].id),
        ("Omar Hassan", "hedging,mulching", False, teams[3].id),
        ("Benito Cruz", "weeding,cleanup", False, teams[3].id),
        # Floater / Backup (1)
        ("Mateo Ruiz", "mowing,hedging,pruning,tree_work", True, None),
    ]
    for name, skills, can_drive, team_id in workers_data:
        db.add(Worker(company_id=company_id, name=name, skills=skills, can_drive=can_drive, status="active", team_id=team_id))

    # (client, addr, zone, jtype, dur, req_w, req_v, req_eq, req_sk, w_start, w_end, prio, start, tid, st, notes)
    jobs_data = [
        ("Oakwood HOA", "142 Oakwood Ave", "Oakwood", "mowing", 120, 4, "truck", "mower_trailer", "mowing", 480, 720, "vip", 480, teams[0].id, "scheduled", "Front & back common lawns"),
        ("Mrs. Henderson", "218 Elm St", "Oakwood", "hedging", 75, 3, "any", "", "hedging", None, None, "normal", 615, teams[0].id, "scheduled", "Boxwood trim"),
        ("Dr. Lin", "405 Birch Ln", "Oakwood", "mowing", 60, 3, "truck", "mower_trailer", "mowing", None, None, "normal", 750, teams[0].id, "scheduled", "Gate code #4412"),

        ("Riverside Plaza", "88 River Rd", "Riverside", "mowing", 105, 3, "truck", "mower_trailer", "mowing", 480, 660, "high", 480, teams[1].id, "scheduled", "Commercial strip"),
        ("The Parkers", "310 Willow Way", "Riverside", "mowing", 60, 3, "truck", "mower_trailer", "mowing", None, None, "normal", 600, teams[1].id, "scheduled", "Dog in backyard"),
        ("Riverside Tennis Club", "500 River Rd", "Riverside", "hedging", 90, 3, "any", "", "hedging", None, None, "normal", 720, teams[1].id, "scheduled", "Perimeter hedges"),

        ("Maple Grove Estates", "12 Maple Dr", "Maple Grove", "tree_work", 150, 4, "truck", "chipper", "tree_work", 480, None, "high", 480, teams[2].id, "scheduled", "Needs dump truck & chipper"),
        ("Mr. Thompson", "77 Cedar Ct", "Maple Grove", "tree_work", 90, 3, "truck", "chipper", "tree_work", None, None, "normal", 645, teams[2].id, "scheduled", "Dead oak limb removal"),
        ("St. Jude Parish", "901 Maple Dr", "Maple Grove", "cleanup", 90, 3, "truck", "", "cleanup", None, None, "normal", 780, teams[2].id, "scheduled", "Storm debris"),

        ("City Boutique Hotel", "20 Main St", "Downtown", "planting", 90, 3, "van", "", "planting", 480, 630, "vip", 480, teams[3].id, "scheduled", "Seasonal flower beds"),
        ("Cafe Botanica", "115 Market St", "Downtown", "pruning", 60, 2, "van", "pruners", "pruning", None, None, "normal", 585, teams[3].id, "scheduled", "Patio planters"),
        ("Mayor's Courtyard", "1 Civic Center", "Downtown", "weeding", 90, 3, "any", "", "weeding", None, None, "high", 705, teams[3].id, "scheduled", "Courtyard detail"),
    ]
    for client, addr, zone, jtype, dur, req_w, req_v, req_eq, req_sk, ws, we, prio, start, tid, st, notes in jobs_data:
        db.add(
            Job(
                company_id=company_id,
                client_name=client,
                address=addr,
                zone=zone,
                job_type=jtype,
                duration_minutes=dur,
                required_workers=req_w,
                required_vehicle_type=req_v,
                required_equipment=req_eq,
                required_skill=req_sk,
                window_start=ws,
                window_end=we,
                priority=prio,
                scheduled_date=today,
                start_minute=start,
                assigned_team_id=tid,
                status=st,
                notes=notes,
            )
        )

    db.add(
        EventLog(
            company_id=company_id,
            event_type="seed",
            description=f"Initialized sample schedule for {today} with 18 workers, 4 teams, 5 vehicles, and 12 jobs.",
        )
    )
    db.commit()
