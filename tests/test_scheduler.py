import asyncio
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai_dispatch import process_dispatch_command
from app.database import Base
from app.models import Job, Team, Vehicle, Worker
from app.scheduler import (
    WORK_END,
    get_warnings,
    handle_rain_out,
    handle_sick_call,
    handle_team_delay,
    handle_vehicle_issue,
    undo_last_change,
)
from app.seed import seed_demo_data


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    session = Session()
    seed_demo_data(session, target_date="2026-12-07")
    yield session
    session.close()


def test_sick_call_deploys_floater_and_keeps_jobs_covered(db):
    carlos = db.query(Worker).filter(Worker.name.like("Carlos%")).first()
    assert carlos is not None
    res = handle_sick_call(db, carlos.id, "2026-12-07")
    db.refresh(carlos)
    assert carlos.status == "sick"
    assert "Mateo Ruiz" in res["summary"]
    unassigned = db.query(Job).filter(Job.status == "unassigned").all()
    assert len(unassigned) == 0


def test_team_delay_offloads_overtime_jobs(db):
    team_alpha = db.query(Team).filter(Team.name == "Team Alpha").first()
    res = handle_team_delay(db, team_alpha.id, 300, "2026-12-07")
    assert "pushed past 4:00 PM" in res["summary"]
    alpha_jobs = db.query(Job).filter(Job.assigned_team_id == team_alpha.id).all()
    for j in alpha_jobs:
        assert (j.start_minute + j.duration_minutes) <= WORK_END


def test_vehicle_breakdown_respects_equipment_and_truck_vs_van(db):
    spare = db.query(Vehicle).filter(Vehicle.name.like("Truck 4%")).first()
    spare.status = "maintenance"
    db.commit()

    truck3 = db.query(Vehicle).filter(Vehicle.name.like("Truck 3%")).first()
    res = handle_vehicle_issue(db, truck3.id, "2026-12-07", "maintenance")
    assert "No spare vehicle available" in res["summary"]

    # Van team must never receive truck-required jobs
    van_team = db.query(Team).join(Vehicle).filter(Vehicle.vehicle_type == "van").first()
    for j in db.query(Job).filter(Job.assigned_team_id == van_team.id).all():
        assert j.required_vehicle_type != "truck"


def test_seat_capacity_warning_triggered(db):
    team_alpha = db.query(Team).filter(Team.name == "Team Alpha").first()
    # Team Alpha has 5 active workers; assign them to 4-seat Truck 4
    truck4 = db.query(Vehicle).filter(Vehicle.name.like("Truck 4%")).first()
    team_alpha.vehicle_id = truck4.id
    db.commit()
    warnings = get_warnings(db, "2026-12-07")
    assert any("only seats 4" in w["message"] for w in warnings)


def test_undo_restores_previous_state(db):
    carlos = db.query(Worker).filter(Worker.name.like("Carlos%")).first()
    handle_sick_call(db, carlos.id, "2026-12-07")
    db.refresh(carlos)
    assert carlos.status == "sick"

    undo_res = undo_last_change(db)
    assert undo_res["ok"] is True
    db.refresh(carlos)
    assert carlos.status == "active"


def test_rain_out_moves_remaining_jobs_to_next_day(db):
    res = handle_rain_out(db, "2026-12-07", "2026-12-08")
    assert res["ok"] is True
    assert res["moved_count"] == 12
    assert db.query(Job).filter(Job.scheduled_date == "2026-12-07").count() == 0
    assert db.query(Job).filter(Job.scheduled_date == "2026-12-08").count() == 12


def test_ai_fallback_parser_handles_sick_and_delay(db):
    res = asyncio.run(process_dispatch_command(db, "Marcus called in sick today", "2026-12-07"))
    assert res["ok"] is True
    marcus = db.query(Worker).filter(Worker.name.like("Marcus%")).first()
    assert marcus.status == "sick"

    res2 = asyncio.run(process_dispatch_command(db, "Team Bravo is running 45 minutes behind", "2026-12-07"))
    assert res2["ok"] is True
    bravo = db.query(Team).filter(Team.name == "Team Bravo").first()
    assert bravo.delay_minutes == 45


def test_server_side_auth_enforced_when_password_set(tmp_path):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "auth.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        assert client.get("/api/board").status_code == 401

        # Weak passwords rejected
        assert client.post("/api/auth/register", json={"company_name": "Greenleaf", "email": "owner@greenleaf.com", "password": "abc1!"}).status_code == 400
        assert client.post("/api/auth/register", json={"company_name": "Greenleaf", "email": "owner@greenleaf.com", "password": "password!"}).status_code == 400
        assert client.post("/api/auth/register", json={"company_name": "Greenleaf", "email": "owner@greenleaf.com", "password": "password1"}).status_code == 400

        reg = client.post("/api/auth/register", json={"company_name": "Greenleaf", "email": "owner@greenleaf.com", "password": "Pass123!"})
        assert reg.status_code == 200
        assert client.get("/api/board").status_code == 200

        client.post("/api/auth/logout")
        assert client.get("/api/board").status_code == 401

        r_wrong_email = client.post("/api/auth/login", json={"email": "other@company.com", "password": "pass123"})
        assert r_wrong_email.status_code == 401
        assert "associated" in r_wrong_email.json()["detail"].lower()

        r_wrong_pw = client.post("/api/auth/login", json={"email": "owner@greenleaf.com", "password": "wrong"})
        assert r_wrong_pw.status_code == 401
        assert "wrong password" in r_wrong_pw.json()["detail"].lower()

        assert client.post("/api/auth/login", json={"email": "owner@greenleaf.com", "password": "Pass123!"}).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_route_optimization_clusters_zones_without_backtracking(db):
    from app.scheduler import rebalance_schedule

    team_alpha = db.query(Team).filter(Team.name == "Team Alpha").first()
    # Clear existing jobs on 2026-12-10 and create ping-ponging B -> C -> B -> C jobs on Team Alpha (home_zone=Oakwood)
    for idx, zone in enumerate(["Riverside", "Oakwood", "Riverside", "Oakwood"]):
        db.add(
            Job(
                client_name=f"Client {idx} ({zone})",
                address=f"{100 + idx} Main",
                zone=zone,
                job_type="mowing",
                duration_minutes=45,
                required_workers=3,
                required_vehicle_type="truck",
                scheduled_date="2026-12-10",
                start_minute=480 + idx * 60,
                assigned_team_id=team_alpha.id,
                status="scheduled",
            )
        )
    db.commit()

    rebalance_schedule(db, "2026-12-10", reason="Test route clustering")
    ordered = (
        db.query(Job)
        .filter(Job.assigned_team_id == team_alpha.id, Job.scheduled_date == "2026-12-10")
        .order_by(Job.start_minute.asc())
        .all()
    )
    zones = [j.zone for j in ordered]
    assert zones == ["Oakwood", "Oakwood", "Riverside", "Riverside"]


def test_morning_start_location_adds_commute_and_packing_list(db):
    from app.scheduler import get_team_packing_list, rebalance_schedule

    team_alpha = db.query(Team).filter(Team.name == "Team Alpha").first()
    # Change Team Alpha's morning start location to Riverside (away from Oakwood jobs)
    team_alpha.home_zone = "Riverside"
    db.commit()

    rebalance_schedule(db, "2026-12-07", reason="Changed morning start")
    first_job = (
        db.query(Job)
        .filter(Job.assigned_team_id == team_alpha.id, Job.scheduled_date == "2026-12-07")
        .order_by(Job.start_minute.asc())
        .first()
    )
    # Since Team Alpha started in Riverside and first job is in Oakwood, start_minute > 480 (8:00 AM)
    assert first_job.start_minute > 480

    alpha_jobs = db.query(Job).filter(Job.assigned_team_id == team_alpha.id, Job.scheduled_date == "2026-12-07").all()
    packing = get_team_packing_list(alpha_jobs)
    assert "Mower Trailer" in packing
    assert "Commercial Mowers" in packing


def test_daily_break_buffer_reserves_60m_for_lunch_and_breaks(db):
    team_alpha = db.query(Team).filter(Team.name == "Team Alpha").first()
    # Add a late job finishing at 4:30 PM (990) — before 5 PM, but leaves only 30m instead of 60m for breaks
    db.add(
        Job(
            client_name="Late Afternoon Client",
            address="999 Oakwood Ave",
            zone="Oakwood",
            job_type="mowing",
            duration_minutes=60,
            required_workers=3,
            required_vehicle_type="truck",
            scheduled_date="2026-12-07",
            start_minute=930,
            assigned_team_id=team_alpha.id,
            status="scheduled",
        )
    )
    db.commit()

    warnings = get_warnings(db, "2026-12-07")
    assert any("30m lunch + two 15m breaks" in w["message"] for w in warnings)


def test_first_time_setup_wizard_api(tmp_path, monkeypatch):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "fresh.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        client.post("/api/auth/register", json={"company_name": "TestCo", "email": "a@testco.com", "password": "Pass123!"})
        r = client.get("/api/board")
        assert r.status_code == 200
        assert r.json()["needs_setup"] is True

        setup_res = client.post(
            "/api/setup",
            json={
                "vehicles": [{"name": "Truck 1", "vehicle_type": "truck", "capacity": 5, "equipment": ""}],
                "teams": [{"name": "Crew A", "home_zone": "Central", "vehicle_index": 0}],
                "workers": [{"name": "John Doe", "skills": "mowing", "can_drive": True, "team_index": 0}],
            },
        )
        assert setup_res.status_code == 200

        r2 = client.get("/api/board")
        assert r2.status_code == 200
        data = r2.json()
        assert data["needs_setup"] is False
        assert len(data["teams"]) == 1
        assert data["teams"][0]["name"] == "Crew A"
        assert data["teams"][0]["workers"][0]["name"] == "John Doe"
    finally:
        app.dependency_overrides.clear()


def test_custom_zones_recurrence_and_ai_site_details(db):
    from app.models import Zone
    from app.scheduler import create_job_with_recurrence

    db.add(Zone(name="Northside"))
    db.commit()

    # Create a weekly job
    res = create_job_with_recurrence(
        db,
        {
            "client_name": "Northside Condo",
            "address": "880 Pine St",
            "zone": "Northside",
            "job_type": "mowing",
            "duration_minutes": 60,
            "required_workers": 3,
            "required_vehicle_type": "truck",
            "scheduled_date": "2026-12-07",
            "recurrence": "weekly",
            "building_type": "HOA / Condo",
            "access_code": "Gate #901",
            "client_present": "Not Home",
            "notes": "Backyard gate on left",
        },
    )
    assert res["occurrences"] == 8
    assert db.query(Job).filter(Job.client_name == "Northside Condo").count() == 8

    # AI dispatcher extracts address, building type, gate code, and client presence
    ai_res = asyncio.run(
        process_dispatch_command(
            db,
            "Add a biweekly mowing job for Mrs. Vega at 410 Elm St in Northside, townhouse, gate code #4412, won't be home, needs truck",
            "2026-12-07",
        )
    )
    assert ai_res["ok"] is True
    vega_job = db.query(Job).filter(Job.client_name == "Mrs. Vega").first()
    assert vega_job is not None
    assert vega_job.address == "410 Elm St"
    assert vega_job.zone == "Northside"
    assert vega_job.recurrence == "biweekly"
    assert vega_job.building_type == "Townhouse"
    assert "4412" in vega_job.access_code
    assert vega_job.client_present == "Not Home"


def test_ai_partial_vehicle_tailgate_restriction_keeps_non_wheeled_jobs(db):
    res = asyncio.run(
        process_dispatch_command(
            db,
            "The back bed door on Truck 1 broke off so it can't hold lawn mowers or things with wheels",
            "2026-12-07",
        )
    )
    assert res["ok"] is True
    team_alpha = db.query(Team).filter(Team.name == "Team Alpha").first()
    # Team Alpha's Truck 1 should still be available, NOT taken completely offline
    assert team_alpha.vehicle.status == "available"
    assert "no_wheeled" in team_alpha.vehicle.equipment
    # Team Alpha should no longer have any mowing jobs, but should keep its hedging job (Mrs. Henderson)
    alpha_jobs = db.query(Job).filter(Job.assigned_team_id == team_alpha.id, Job.scheduled_date == "2026-12-07").all()
    assert all(j.job_type != "mowing" for j in alpha_jobs)
    assert any(j.client_name == "Mrs. Henderson" for j in alpha_jobs)


def test_universal_ai_primitives_and_undo(db):
    from app.ai_dispatch import execute_parsed_actions

    henderson = db.query(Job).filter(Job.client_name == "Mrs. Henderson").first()
    bravo = db.query(Team).filter(Team.name == "Team Bravo").first()
    jake = db.query(Worker).filter(Worker.name.like("Jake%")).first()

    res = asyncio.run(
        execute_parsed_actions(
            db,
            [
                {"action": "reassign_job", "job_id": henderson.id, "team_id": bravo.id, "notes": "Save gas on return trip"},
                {"action": "update_job_constraints", "job_id": henderson.id, "window_start": 720},
                {"action": "move_worker", "worker_id": jake.id, "team_id": bravo.id},
                {"action": "note", "message": "Moved Mrs. Henderson and Jake to Team Bravo to reduce driving."},
            ],
            "2026-12-07",
            mode="llm",
        )
    )
    assert res["ok"] is True
    db.refresh(henderson)
    db.refresh(jake)
    assert henderson.assigned_team_id == bravo.id
    assert henderson.start_minute >= 720
    assert jake.team_id == bravo.id
    assert "reduce driving" in res["summary"]

    # 1-click Undo must revert all of those edits together
    undo_res = undo_last_change(db)
    assert undo_res["ok"] is True
    db.refresh(henderson)
    db.refresh(jake)
    assert henderson.assigned_team_id != bravo.id
    assert jake.team_id != bravo.id


def test_dynamic_daily_teams_and_real_coords_routing(db):
    from app.scheduler import auto_form_daily_teams, travel_minutes

    # Real coordinate distance: Austin Downtown (30.2672, -97.7431) to Round Rock (30.5083, -97.6789) ~ 17 miles -> ~46 min
    mins = travel_minutes("Austin", "Round Rock", (30.2672, -97.7431), (30.5083, -97.6789))
    assert 35 <= mins <= 60

    # Put all workers into the unassigned pool and auto-form daily teams
    for w in db.query(Worker).all():
        w.team_id = None
    db.commit()

    res = auto_form_daily_teams(db, "2026-12-07")
    assert res["ok"] is True
    active_teams = db.query(Team).filter(Team.active.is_(True)).all()
    assert len(active_teams) >= 2
    for t in active_teams:
        active_w = [w for w in t.workers if w.status == "active"]
        assert len(active_w) >= 1
        assert any(w.can_drive for w in active_w)


def test_future_worker_availability_and_nearby_only_borrowing(db):
    from app.models import WorkerAvailability
    from app.scheduler import create_job_with_recurrence

    # 1. Future availability: "Carlos can only work until 13:30 on Dec 12th"
    res = asyncio.run(
        process_dispatch_command(db, "Carlos can only work until 13:30 on Dec 12th", "2026-12-07")
    )
    assert res["ok"] is True
    carlos = db.query(Worker).filter(Worker.name.like("Carlos%")).first()
    av = db.query(WorkerAvailability).filter(WorkerAvailability.worker_id == carlos.id, WorkerAvailability.date == "2026-12-12").first()
    assert av is not None
    assert av.available_until == 13 * 60 + 30  # 810

    # 2. Nearby-only borrowing: Team Alpha (Oakwood) vs Team Bravo (Riverside, >20m away)
    # Remove floater Mateo so only Team Bravo could possibly donate
    mateo = db.query(Worker).filter(Worker.name.like("Mateo%")).first()
    mateo.status = "off"
    db.commit()

    jake = db.query(Worker).filter(Worker.name.like("Jake%")).first()
    sick_res = handle_sick_call(db, jake.id, "2026-12-07")
    # Should NOT borrow from far-away Team Bravo
    assert "Borrowed nearby worker" not in sick_res["summary"]


def test_bulk_csv_import_and_saved_clients(tmp_path):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "bulk.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        reg = client.post("/api/auth/register", json={"company_name": "BulkCo", "email": "b@bulk.com", "password": "Pass123!"})
        cid_co = reg.json()["company_id"]
        s = TestSession()
        seed_demo_data(s, target_date="2026-12-07", company_id=cid_co)
        s.close()

        res = client.post(
            "/api/jobs/bulk",
            json={
                "scheduled_date": "2026-12-07",
                "raw_text": (
                    "Client,Address,Zone,Type,Minutes,Vehicle,Notes\n"
                    "Bulk Client A | 10 King St | Oakwood | mowing | 60 | truck | Gate #11\n"
                    "Bulk Client B, 22 Queen St, Riverside, hedging, 45, any, Side yard"
                ),
            },
        )
        assert res.status_code == 200
        assert res.json()["created"] == 2

        board = client.get("/api/board?target_date=2026-12-07").json()
        client_names = [c["name"] for c in board["clients"]]
        assert "Bulk Client A" in client_names
        assert "Bulk Client B" in client_names
    finally:
        app.dependency_overrides.clear()


def test_jobber_csv_import_clients_and_jobs(tmp_path):
    from datetime import date
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "jobber.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        reg = client.post("/api/auth/register", json={"company_name": "JobberCo", "email": "j@jobber.com", "password": "Pass123!"})
        cid_co = reg.json()["company_id"]
        s = TestSession()
        seed_demo_data(s, target_date=date.today().isoformat(), company_id=cid_co)
        s.close()

        clients_csv = (
            "First Name,Last Name,Service Street 1,Service City,Notes\n"
            "Elena,Moreau,77 Maple Ave,Thornhill,Gate code #8821\n"
        )
        today_str = date.today().isoformat()
        jobs_csv = (
            "Client Name,Service Address,Service City,Title,Start Date,Duration,Frequency,Instructions\n"
            f"Elena Moreau,77 Maple Ave,Thornhill,Lawn Mowing,2025-05-01,90,Weekly,Past visit\n"
            f"Elena Moreau,77 Maple Ave,Thornhill,Lawn Mowing,{today_str},90,Weekly,Today visit\n"
        )
        res = client.post("/api/import/jobber", json={"clients_csv": clients_csv, "jobs_csv": jobs_csv})
        assert res.status_code == 200
        data = res.json()
        assert data["clients_imported"] == 1
        assert data["jobs_imported"] == 2

        board = client.get(f"/api/board?target_date={today_str}").json()
        assert any(c["name"] == "Elena Moreau" and "8821" in c["access_code"] for c in board["clients"])
        assert any(j["client_name"] == "Elena Moreau" for j in board["jobs"])

        # Re-importing the exact same files must disregard them as duplicates
        res_dup = client.post("/api/import/jobber", json={"clients_csv": clients_csv, "jobs_csv": jobs_csv})
        assert res_dup.status_code == 200
        dup_data = res_dup.json()
        assert dup_data["clients_imported"] == 0
        assert dup_data["jobs_imported"] == 0
        assert dup_data["skipped_duplicates"] == 2

        # Quick Plan Day from saved clients
        cid = board["clients"][0]["id"]
        plan_res = client.post("/api/jobs/plan-day", json={"scheduled_date": "2026-12-20", "items": [{"client_id": cid}]})
        assert plan_res.status_code == 200
        assert plan_res.json()["created"] == 1
    finally:
        app.dependency_overrides.clear()


def test_add_team_after_setup_and_ai_location_cleanup(db):
    from app.ai_dispatch import run_location_cleanup
    from app.models import Zone

    # Add a typo zone and an accidental street address as a zone
    db.add(Zone(name="Thornhil"))
    db.add(Zone(name="142 Oak St"))
    db.add(Job(client_name="Typo Client", address="TBD", zone="142 Oak St", job_type="mowing", scheduled_date="2026-12-07", status="unassigned"))
    db.commit()

    res = asyncio.run(run_location_cleanup(db))
    assert res["ok"] is True
    assert res["changes"] >= 2

    z_names = {z.name for z in db.query(Zone).all()}
    assert "Thornhill" in z_names
    assert "Thornhil" not in z_names
    assert "142 Oak St" not in z_names

    # Verify the street address was moved into Job.address
    j = db.query(Job).filter(Job.client_name == "Typo Client").first()
    assert j.address == "142 Oak St"
    assert j.zone == "Central"


def test_delete_endpoints_for_team_worker_vehicle_client(tmp_path):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "del.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        reg = client.post("/api/auth/register", json={"company_name": "DelCo", "email": "d@del.com", "password": "Pass123!"})
        cid_co = reg.json()["company_id"]
        s = TestSession()
        seed_demo_data(s, target_date="2026-12-07", company_id=cid_co)
        s.close()

        board = client.get("/api/board?target_date=2026-12-07").json()
        team_id = board["teams"][0]["id"]
        worker_id = board["teams"][0]["workers"][0]["id"]
        veh_id = board["vehicles"][0]["id"]

        assert client.delete(f"/api/workers/{worker_id}").status_code == 200
        assert client.delete(f"/api/teams/{team_id}").status_code == 200
        assert client.delete(f"/api/vehicles/{veh_id}").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_team_toggle_edit_job_worker_and_clear_day(tmp_path):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "polish.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        reg = client.post("/api/auth/register", json={"company_name": "DelCo", "email": "d@del.com", "password": "Pass123!"})
        cid_co = reg.json()["company_id"]
        s = TestSession()
        seed_demo_data(s, target_date="2026-12-07", company_id=cid_co)
        s.close()

        board = client.get("/api/board?target_date=2026-12-07").json()
        tid = board["teams"][0]["id"]
        wid = board["teams"][0]["workers"][0]["id"]
        jid = board["jobs"][0]["id"]

        # Toggle team inactive/active
        assert client.post(f"/api/teams/{tid}/active", json={"active": False}).status_code == 200
        assert client.post(f"/api/teams/{tid}/active", json={"active": True}).status_code == 200

        # Edit worker skills & driver
        assert client.post(f"/api/workers/{wid}/status", json={"can_drive": False, "skills": "tree_work"}).status_code == 200

        # Edit job gate code & notes
        assert client.post(f"/api/jobs/{jid}/update", json={"access_code": "Gate #777", "notes": "Updated note"}).status_code == 200

        # Clear day keeps teams & workers intact
        clr = client.post("/api/jobs/clear-day?target_date=2026-12-07")
        assert clr.status_code == 200
        assert clr.json()["cleared"] == 12
        b2 = client.get("/api/board?target_date=2026-12-07").json()
        assert len(b2["jobs"]) == 0
        assert len(b2["teams"]) == 4

        # Feedback loop test
        fb = client.post("/api/feedback", json={"category": "bug", "author": "Manager", "message": "Button too small on mobile"})
        assert fb.status_code == 200
        fb_list = client.get("/api/feedback").json()["items"]
        assert len(fb_list) == 1
        assert fb_list[0]["message"] == "Button too small on mobile"
        assert client.post(f"/api/feedback/{fb_list[0]['id']}/resolve").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_multi_tenant_isolation_between_companies(tmp_path):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "mt.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        c1 = TestClient(app)
        c1.post("/api/auth/register", json={"company_name": "Alpha Lawn", "email": "a@alpha.com", "password": "Pass123!"})
        c1.post("/api/setup", json={
            "zones": ["Thornhill"],
            "vehicles": [{"name": "Alpha Truck", "vehicle_type": "truck", "capacity": 5}],
            "workers": [{"name": "Alice Driver", "can_drive": True, "skills": "mowing"}],
        })

        c2 = TestClient(app)
        c2.post("/api/auth/register", json={"company_name": "Beta Gardens", "email": "b@beta.com", "password": "Pass123!"})
        b2 = c2.get("/api/board").json()
        assert b2["company_name"] == "Beta Gardens"
        assert b2["needs_setup"] is True
        assert len(b2["teams"]) == 0
        assert len(b2["vehicles"]) == 0
    finally:
        app.dependency_overrides.clear()


def test_industry_adaptive_onboarding_and_packing_list(tmp_path):
    from app.database import get_db
    from app.main import app

    db_file = tmp_path / "ind.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=eng)
    TestSession = sessionmaker(bind=eng)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        c = TestClient(app)
        c.post("/api/auth/register", json={
            "company_name": "Sparkle Pro Cleaning",
            "email": "ops@sparkle.com",
            "password": "Pass123!",
            "industry": "cleaning",
        })
        c.post("/api/setup", json={
            "industry": "cleaning",
            "zones": ["Downtown"],
            "vehicles": [{"name": "Service Van 1", "vehicle_type": "van", "capacity": 4}],
            "workers": [{"name": "Sarah Lee", "can_drive": True, "skills": "deep_clean"}],
        })
        c.post("/api/jobs", json={
            "client_name": "Metro Office",
            "address": "100 King St",
            "zone": "Downtown",
            "job_type": "deep_clean",
            "duration_minutes": 120,
            "required_workers": 1,
            "required_vehicle_type": "van",
            "scheduled_date": "2026-12-08",
        })
        board = c.get("/api/board?target_date=2026-12-08").json()
        assert board["industry"] == "cleaning"
        assert any(t["type"] == "deep_clean" for t in board["industry_profile"]["templates"])
        assert "Steam Cleaner" in board["teams"][0]["packing_list"]
    finally:
        app.dependency_overrides.clear()


def test_skill_fallback_and_tomorrow_specialist_suggestion(db):
    from app.models import CompanyAccount
    from app.scheduler import rebalance_schedule

    co = CompanyAccount(company_name="SkillCo", email="skill@test.com", password_hash="x", industry="landscaping")
    db.add(co)
    db.flush()

    # Team A has mowing only; Team B has hedging (related to tree_work); Sam has tree_work but is off today
    v1 = Vehicle(company_id=co.id, name="Truck 1", vehicle_type="truck", capacity=4, status="available")
    v2 = Vehicle(company_id=co.id, name="Truck 2", vehicle_type="truck", capacity=4, status="available")
    db.add_all([v1, v2])
    db.flush()

    t1 = Team(company_id=co.id, name="Team Alpha", home_zone="Central", vehicle_id=v1.id, active=True)
    t2 = Team(company_id=co.id, name="Team Bravo", home_zone="Central", vehicle_id=v2.id, active=True)
    db.add_all([t1, t2])
    db.flush()

    db.add_all([
        Worker(company_id=co.id, name="W1", team_id=t1.id, can_drive=True, status="active", skills="mowing"),
        Worker(company_id=co.id, name="W2", team_id=t2.id, can_drive=True, status="active", skills="hedging"),
        Worker(company_id=co.id, name="Sam Specialist", team_id=None, can_drive=True, status="off", skills="tree_work"),
    ])
    db.add(Job(
        company_id=co.id,
        client_name="Elm Tree Client",
        address="88 Elm St",
        zone="Central",
        job_type="tree_work",
        required_skill="tree_work",
        duration_minutes=60,
        required_workers=1,
        required_vehicle_type="truck",
        scheduled_date="2026-12-08",
        status="unassigned",
    ))
    db.commit()

    res = rebalance_schedule(db, "2026-12-08", reason="Test skill fallback", company_id=co.id)
    job = db.query(Job).filter(Job.client_name == "Elm Tree Client").first()
    # Must NOT drop the job; should pick Team Bravo (closest skill 'hedging') over Team Alpha ('mowing')
    assert job.status == "scheduled"
    assert job.assigned_team_id == t2.id
    assert any("Sam Specialist" in w["message"] and "2026-12-09" in w["message"] for w in res["warnings"])


def test_midday_vehicle_breakdown_does_not_teleport_spare(db):
    from app.models import CompanyAccount

    co = CompanyAccount(company_name="MiddayCo", email="midday@test.com", password_hash="x", industry="landscaping")
    db.add(co)
    db.flush()

    v1 = Vehicle(company_id=co.id, name="Truck 1", vehicle_type="truck", capacity=4, status="available")
    v2 = Vehicle(company_id=co.id, name="Truck 2", vehicle_type="truck", capacity=4, status="available")
    spare = Vehicle(company_id=co.id, name="Spare Truck", vehicle_type="truck", capacity=4, status="available")
    db.add_all([v1, v2, spare])
    db.flush()

    t1 = Team(company_id=co.id, name="Team 1", home_zone="Central", vehicle_id=v1.id, active=True)
    t2 = Team(company_id=co.id, name="Team 2", home_zone="Central", vehicle_id=v2.id, active=True)
    db.add_all([t1, t2])
    db.flush()

    db.add_all([
        Worker(company_id=co.id, name="A1", team_id=t1.id, can_drive=True, status="active", skills="mowing"),
        Worker(company_id=co.id, name="B1", team_id=t2.id, can_drive=True, status="active", skills="mowing"),
    ])
    j_done = Job(
        company_id=co.id, client_name="Done Job", address="1 Main", zone="Central",
        job_type="mowing", duration_minutes=60, required_workers=1, required_vehicle_type="truck",
        scheduled_date="2026-12-08", assigned_team_id=t1.id, start_minute=480, status="completed",
    )
    j_rem = Job(
        company_id=co.id, client_name="Afternoon Job", address="2 Main", zone="Central",
        job_type="mowing", duration_minutes=60, required_workers=1, required_vehicle_type="truck",
        scheduled_date="2026-12-08", assigned_team_id=t1.id, start_minute=540, status="scheduled",
    )
    db.add_all([j_done, j_rem])
    db.commit()

    res = asyncio.run(process_dispatch_command(db, "Truck 1 got a flat tire and can't run for the rest of the day", "2026-12-08", company_id=co.id))
    assert res["ok"] is True
    db.refresh(t1)
    db.refresh(j_rem)
    # Team 1 must NOT teleport onto Spare Truck mid-day; remaining job moves to active Team 2
    assert t1.vehicle_id is None
    assert j_rem.assigned_team_id == t2.id
    assert "Mid-day breakdown" in res["summary"]


def test_forgot_password_email_code_and_reset(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database import Base, get_db
    import app.main as main_mod
    from app.main import app

    db_path = tmp_path / "test_reset.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    sent_codes = []

    async def fake_send_email(to_email: str, code: str):
        sent_codes.append((to_email, code))

    monkeypatch.setattr(main_mod, "_send_reset_email", fake_send_email)
    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        assert client.post("/api/auth/register", json={"company_name": "ResetCo", "email": "user@resetco.com", "password": "OldPass1!"}).status_code == 200
        client.post("/api/auth/logout")

        # Unknown email rejected
        assert client.post("/api/auth/forgot-password", json={"email": "missing@resetco.com"}).status_code == 404

        # Valid email sends code
        r_forgot = client.post("/api/auth/forgot-password", json={"email": "user@resetco.com"})
        assert r_forgot.status_code == 200
        assert len(sent_codes) == 1
        code = sent_codes[0][1]

        # Wrong code rejected
        assert client.post("/api/auth/verify-reset-code", json={"email": "user@resetco.com", "code": "000000"}).status_code == 400
        # Valid code verified
        assert client.post("/api/auth/verify-reset-code", json={"email": "user@resetco.com", "code": code}).status_code == 200

        # Mismatched or weak passwords rejected
        assert client.post("/api/auth/reset-password", json={"email": "user@resetco.com", "code": code, "password": "NewPass1!", "confirm_password": "Other1!"}).status_code == 400
        assert client.post("/api/auth/reset-password", json={"email": "user@resetco.com", "code": code, "password": "weak", "confirm_password": "weak"}).status_code == 400

        # Valid reset succeeds and allows login with new password
        assert client.post("/api/auth/reset-password", json={"email": "user@resetco.com", "code": code, "password": "NewPass2!", "confirm_password": "NewPass2!"}).status_code == 200
        assert client.post("/api/auth/login", json={"email": "user@resetco.com", "password": "OldPass1!"}).status_code == 401
        assert client.post("/api/auth/login", json={"email": "user@resetco.com", "password": "NewPass2!"}).status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_automatic_ics_calendar_feed_sync_on_board_load(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.database import Base, get_db
    from app.main import app
    import app.ics_sync as ics_mod

    db_path = tmp_path / "test_ics.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        s = TestSession()
        try:
            yield s
        finally:
            s.close()

    sample_ics = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:jobber-visit-101\r\n"
        "DTSTART:20261214T090000\r\n"
        "DTEND:20261214T103000\r\n"
        "SUMMARY:Maple Estates - Mowing\r\n"
        "LOCATION:45 Maple Rd, Thornhill\r\n"
        "DESCRIPTION:Gate code 1234\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:jobber-visit-102\r\n"
        "DTSTART:20261215T110000\r\n"
        "DTEND:20261215T120000\r\n"
        "SUMMARY:Tomorrow Client\r\n"
        "LOCATION:99 Pine St\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )

    class FakeResp:
        text = sample_ics
        def raise_for_status(self): pass

    monkeypatch.setattr(ics_mod.httpx, "get", lambda *a, **kw: FakeResp())
    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        assert client.post("/api/auth/register", json={"company_name": "SyncCo", "email": "sync@co.com", "password": "Pass123!"}).status_code == 200
        client.post("/api/setup", json={
            "industry": "landscaping",
            "zones": ["Thornhill"],
            "vehicles": [{"name": "Truck 1", "vehicle_type": "truck", "capacity": 4}],
            "workers": [
                {"name": "Driver A", "can_drive": True, "skills": "mowing"},
                {"name": "Crew B", "can_drive": False, "skills": "mowing"},
            ],
        })
        client.post("/api/teams/auto-form?target_date=2026-12-14")

        # Save feed URL & sync
        r_save = client.post("/api/integrations/calendar-feed", json={"feed_url": "https://getjobber.com/cal/test.ics", "target_date": "2026-12-14"})
        assert r_save.status_code == 200
        assert r_save.json()["added"] == 1

        # Loading board on another day auto-syncs that day's visit without duplicating
        board = client.get("/api/board?target_date=2026-12-15").json()
        assert len(board["jobs"]) == 1
        assert board["jobs"][0]["client_name"] == "Tomorrow Client"

        # Reloading same day does NOT duplicate
        board2 = client.get("/api/board?target_date=2026-12-14").json()
        assert len(board2["jobs"]) == 1
        assert board2["jobs"][0]["client_name"] == "Maple Estates - Mowing"
        assert board2["jobs"][0]["zone"] == "Thornhill"
    finally:
        app.dependency_overrides.clear()
