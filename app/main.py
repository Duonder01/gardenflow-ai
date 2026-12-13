from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import smtplib
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import Cookie, Depends, FastAPI, HTTPException, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.ai_dispatch import process_dispatch_command, run_location_cleanup
from app.database import Base, engine, ensure_schema_migrations, get_db
from app.gumroad import verify_gumroad_license
from app.ics_sync import sync_calendar_feed
from app.industries import INDUSTRY_PROFILES, get_industry_profile
from app.models import (
    AppSetting,
    Client,
    CompanyAccount,
    EventLog,
    Feedback,
    Job,
    PasswordResetCode,
    Team,
    Vehicle,
    Worker,
    WorkerAvailability,
    Zone,
)
from app.scheduler import (
    _sc,
    auto_form_daily_teams,
    capture_snapshot,
    create_job_with_recurrence,
    fmt_time,
    geocode_place,
    get_schedule_settings,
    get_team_packing_list,
    get_warnings,
    handle_rain_out,
    handle_sick_call,
    handle_team_delay,
    handle_vehicle_issue,
    rebalance_schedule,
    undo_last_change,
)
from app.seed import seed_demo_data

load_dotenv()

Base.metadata.create_all(bind=engine)
ensure_schema_migrations()

app = FastAPI(title="FieldFlow — Crew & Dispatch Platform", version="2.0.0")

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_SESSION_SECRET = os.getenv("SESSION_SECRET", secrets.token_hex(32))
_BUILD_ID = os.getenv("RENDER_GIT_COMMIT", "")[:8] or secrets.token_hex(4)


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"{salt}${dk.hex()}"


def _verify_password(password: str, stored: str) -> bool:
    try:
        salt, hex_dk = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
        return hmac.compare_digest(dk.hex(), hex_dk)
    except Exception:
        return False


def _make_session_token(company_id: int) -> str:
    payload = str(company_id)
    sig = hmac.new(_SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _parse_session_token(token: Optional[str]) -> Optional[int]:
    if not token or "." not in token:
        return None
    payload, sig = token.split(".", 1)
    expected_sig = hmac.new(_SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        return int(payload)
    except ValueError:
        return None


def get_current_company(
    gf_session: Optional[str] = Cookie(default=None),
    db: Session = Depends(get_db),
) -> CompanyAccount:
    cid = _parse_session_token(gf_session)
    if cid is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    acc = db.query(CompanyAccount).filter(CompanyAccount.id == cid).first()
    if not acc:
        raise HTTPException(status_code=401, detail="Session expired. Please sign in again.")
    return acc


# --- Pydantic Schemas ---

class RegisterIn(BaseModel):
    company_name: str
    email: str
    password: str
    industry: str = "landscaping"
    license_key: Optional[str] = ""


class LoginIn(BaseModel):
    email: str
    password: str


class DispatchPromptIn(BaseModel):
    prompt: str
    target_date: Optional[str] = None


class DelayIn(BaseModel):
    delay_minutes: int
    target_date: Optional[str] = None


class StartLocationIn(BaseModel):
    start_zone: str
    target_date: Optional[str] = None


class VehicleStatusIn(BaseModel):
    status: str
    target_date: Optional[str] = None


class WorkerStatusIn(BaseModel):
    status: Optional[str] = None
    team_id: Optional[int] = None
    can_drive: Optional[bool] = None
    skills: Optional[str] = None
    target_date: Optional[str] = None


class JobCreateIn(BaseModel):
    client_name: str
    address: str
    zone: str = "Central"
    job_type: str = "mowing"
    duration_minutes: int = 60
    required_workers: int = 3
    required_vehicle_type: str = "any"
    required_equipment: str = ""
    required_skill: str = ""
    window_start: Optional[int] = None
    window_end: Optional[int] = None
    priority: str = "normal"
    scheduled_date: Optional[str] = None
    recurrence: str = "none"
    building_type: str = ""
    access_code: str = ""
    client_present: str = ""
    notes: str = ""


class JobReassignIn(BaseModel):
    team_id: Optional[int] = None
    status: Optional[str] = None
    duration_minutes: Optional[int] = None
    required_workers: Optional[int] = None
    required_vehicle_type: Optional[str] = None
    priority: Optional[str] = None
    address: Optional[str] = None
    zone: Optional[str] = None
    job_type: Optional[str] = None
    access_code: Optional[str] = None
    building_type: Optional[str] = None
    client_present: Optional[str] = None
    notes: Optional[str] = None
    target_date: Optional[str] = None


class TeamActiveIn(BaseModel):
    active: bool


class FeedbackIn(BaseModel):
    category: str = "bug"
    message: str
    author: Optional[str] = ""


class ScheduleSettingsIn(BaseModel):
    work_start: int
    work_end: int
    break_buffer: int
    industry: Optional[str] = None
    target_date: Optional[str] = None


class TeamVehicleIn(BaseModel):
    vehicle_id: Optional[int] = None
    target_date: Optional[str] = None


class RainOutIn(BaseModel):
    from_date: Optional[str] = None
    to_date: Optional[str] = None


class BulkJobsIn(BaseModel):
    raw_text: str
    scheduled_date: Optional[str] = None


class JobberImportIn(BaseModel):
    clients_csv: Optional[str] = ""
    jobs_csv: Optional[str] = ""
    clients_csvs: list[str] = []
    jobs_csvs: list[str] = []


class PlanDayItem(BaseModel):
    client_id: int
    job_type: Optional[str] = None
    duration_minutes: Optional[int] = None
    required_vehicle_type: Optional[str] = None


class PlanDayIn(BaseModel):
    scheduled_date: Optional[str] = None
    items: list[PlanDayItem]


class SetupVehicleIn(BaseModel):
    name: str
    vehicle_type: str = "truck"
    capacity: int = 5
    equipment: str = ""


class SetupTeamIn(BaseModel):
    name: str
    home_zone: str = "Central"
    vehicle_index: Optional[int] = None


class SetupWorkerIn(BaseModel):
    name: str
    skills: str = "mowing,hedging"
    can_drive: bool = False
    team_index: Optional[int] = None


class CompanySetupIn(BaseModel):
    industry: Optional[str] = None
    zones: list[str] = []
    vehicles: list[SetupVehicleIn]
    teams: list[SetupTeamIn] = []
    workers: list[SetupWorkerIn]


class ZoneIn(BaseModel):
    name: str


class CreateTeamIn(BaseModel):
    name: str
    home_zone: str = "Central"
    vehicle_id: Optional[int] = None


class CreateWorkerIn(BaseModel):
    name: str
    skills: str = "mowing,hedging"
    can_drive: bool = False
    team_id: Optional[int] = None


# --- Public Routes ---

@app.get("/")
def serve_ui():
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    html = html.replace("</head>", f'<script>window.__GF_BUILD__ = "{_BUILD_ID}";</script></head>', 1)
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/health")
def health():
    return JSONResponse(content={"status": "ok", "build": _BUILD_ID}, headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/auth/config")
def auth_config(gf_session: Optional[str] = Cookie(default=None), db: Session = Depends(get_db)):
    cid = _parse_session_token(gf_session)
    acc = db.query(CompanyAccount).filter(CompanyAccount.id == cid).first() if cid else None
    return {
        "authenticated": acc is not None,
        "company_name": acc.company_name if acc else "",
        "email": acc.email if acc else "",
        "industry": acc.industry if acc else "landscaping",
        "industries": {k: v["label"] for k, v in INDUSTRY_PROFILES.items()},
        "gumroad_required": bool(os.getenv("GUMROAD_PRODUCT_ID", "").strip()),
    }


def _validate_password_strength(pw: str) -> None:
    if len(pw) < 6 or not any(c.isdigit() for c in pw) or not any(not c.isalnum() for c in pw):
        raise HTTPException(
            status_code=400,
            detail="Password must be at least 6 characters and include at least 1 number and 1 symbol.",
        )


async def _send_reset_email(to_email: str, code: str) -> None:
    """Send password reset verification code via Resend API or SMTP."""
    subject = "FieldFlow Password Reset Code"
    body_text = (
        f"Your FieldFlow verification code is: {code}\n\n"
        "This code expires in 15 minutes. If you did not request a password reset, you can ignore this email."
    )

    resend_key = os.getenv("RESEND_API_KEY", "").strip()
    if resend_key:
        from_addr = os.getenv("RESEND_FROM", "FieldFlow <onboarding@resend.dev>").strip()
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={"from": from_addr, "to": [to_email], "subject": subject, "text": body_text},
            )
            if resp.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"Could not send reset email ({resp.status_code}).")
        return

    brevo_key = os.getenv("BREVO_API_KEY", "").strip()
    if brevo_key:
        sender_email = (os.getenv("BREVO_FROM") or os.getenv("SMTP_USER") or "").strip()
        if not sender_email:
            raise HTTPException(status_code=503, detail="Set BREVO_FROM (your verified sender email) in Render.")
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={"api-key": brevo_key, "Content-Type": "application/json"},
                json={
                    "sender": {"name": "FieldFlow", "email": sender_email},
                    "to": [{"email": to_email}],
                    "subject": subject,
                    "textContent": body_text,
                },
            )
            if resp.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"Brevo email error ({resp.status_code}): {resp.text[:120]}")
        return

    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_pass = os.getenv("SMTP_PASS", "").strip()
    if smtp_host and smtp_user and smtp_pass:
        smtp_port = int(os.getenv("SMTP_PORT", "587"))
        smtp_from = os.getenv("SMTP_FROM", smtp_user).strip()
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = to_email
        msg.set_content(body_text)
        try:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=15) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to send reset email: {str(exc)[:100]}")
        return

    raise HTTPException(
        status_code=503,
        detail="Email service is not configured on the server yet. Set RESEND_API_KEY or SMTP_HOST/SMTP_USER/SMTP_PASS in Render.",
    )


class ForgotPasswordIn(BaseModel):
    email: str


class VerifyResetCodeIn(BaseModel):
    email: str
    code: str


class ResetPasswordIn(BaseModel):
    email: str
    code: str
    password: str
    confirm_password: str


@app.post("/api/auth/register")
async def auth_register(body: RegisterIn, response: Response, db: Session = Depends(get_db)):
    cname = (body.company_name or "").strip()
    email = (body.email or "").strip().lower()
    pw = (body.password or "").strip()
    if not cname:
        raise HTTPException(status_code=400, detail="Please enter your company name.")
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    _validate_password_strength(pw)

    if db.query(CompanyAccount).filter(CompanyAccount.email == email).first():
        raise HTTPException(status_code=400, detail="An account with that email already exists.")

    gum = await verify_gumroad_license(body.license_key or "")
    if not gum["valid"]:
        raise HTTPException(status_code=403, detail=gum.get("message", "Invalid Gumroad license key."))

    is_first = db.query(CompanyAccount).count() == 0
    acc = CompanyAccount(
        company_name=cname[:120],
        email=email[:160],
        password_hash=_hash_password(pw),
        industry=(body.industry or "landscaping").strip().lower()[:60],
        gumroad_license_key=(body.license_key or "").strip()[:120],
    )
    db.add(acc)
    db.commit()
    db.refresh(acc)

    # Claim any pre-multi-tenant rows if this is the very first account
    if is_first:
        for tbl in (AppSetting, Zone, Client, Vehicle, Team, Worker, WorkerAvailability, Job, EventLog, Feedback):
            db.query(tbl).filter(tbl.company_id.is_(None)).update({"company_id": acc.id})
        db.commit()

    response.set_cookie(
        key="gf_session",
        value=_make_session_token(acc.id),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 14,
    )
    return {"authenticated": True, "company_id": acc.id, "company_name": acc.company_name, "email": acc.email}


@app.post("/api/auth/forgot-password")
async def auth_forgot_password(body: ForgotPasswordIn, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    acc = db.query(CompanyAccount).filter(CompanyAccount.email == email).first()
    if not acc:
        raise HTTPException(status_code=404, detail="That email doesn't exist or isn't associated with an account.")

    code = f"{secrets.randbelow(1_000_000):06d}"
    await _send_reset_email(email, code)

    db.query(PasswordResetCode).filter(PasswordResetCode.email == email, PasswordResetCode.used.is_(False)).update({"used": True})
    db.add(
        PasswordResetCode(
            email=email,
            code_hash=_hash_password(code),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
            used=False,
            attempts=0,
        )
    )
    db.commit()
    return {"ok": True, "message": "Verification code sent to your email."}


def _get_valid_reset_row(db: Session, email: str, code: str) -> PasswordResetCode:
    row = (
        db.query(PasswordResetCode)
        .filter(PasswordResetCode.email == email, PasswordResetCode.used.is_(False))
        .order_by(PasswordResetCode.id.desc())
        .first()
    )
    if not row:
        raise HTTPException(status_code=400, detail="No active reset code found. Please request a new code.")
    exp = row.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        row.used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Verification code expired. Please request a new code.")
    if (row.attempts or 0) >= 5:
        row.used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Too many incorrect attempts. Please request a new code.")
    if not _verify_password(code.strip(), row.code_hash):
        row.attempts = (row.attempts or 0) + 1
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid verification code.")
    return row


@app.post("/api/auth/verify-reset-code")
def auth_verify_reset_code(body: VerifyResetCodeIn, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    _get_valid_reset_row(db, email, body.code or "")
    return {"ok": True, "message": "Identity verified. Enter your new password."}


@app.post("/api/auth/reset-password")
def auth_reset_password(body: ResetPasswordIn, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    pw = (body.password or "").strip()
    confirm_pw = (body.confirm_password or "").strip()
    if pw != confirm_pw:
        raise HTTPException(status_code=400, detail="Passwords do not match.")
    _validate_password_strength(pw)

    row = _get_valid_reset_row(db, email, body.code or "")
    acc = db.query(CompanyAccount).filter(CompanyAccount.email == email).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found.")

    acc.password_hash = _hash_password(pw)
    row.used = True
    db.commit()
    return {"ok": True, "message": "Password reset successfully. Please sign in with your new password."}


@app.post("/api/auth/login")
def auth_login(body: LoginIn, response: Response, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    pw = (body.password or "").strip()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    acc = db.query(CompanyAccount).filter(CompanyAccount.email == email).first()
    if not acc:
        raise HTTPException(status_code=401, detail="That email doesn't exist or isn't associated with an account.")
    if not _verify_password(pw, acc.password_hash):
        raise HTTPException(status_code=401, detail="Wrong password.")

    response.set_cookie(
        key="gf_session",
        value=_make_session_token(acc.id),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 14,
    )
    return {"authenticated": True, "company_id": acc.id, "company_name": acc.company_name, "email": acc.email}


@app.post("/api/auth/forgot-password")
async def auth_forgot_password(body: ForgotPasswordIn, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    if "@" not in email or "." not in email.split("@")[-1]:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    acc = db.query(CompanyAccount).filter(CompanyAccount.email == email).first()
    if not acc:
        raise HTTPException(status_code=404, detail="That email doesn't exist or isn't associated with an account.")

    code = f"{secrets.randbelow(1_000_000):06d}"
    await _send_reset_email(email, code)

    db.query(PasswordResetCode).filter(PasswordResetCode.email == email, PasswordResetCode.used.is_(False)).update({"used": True})
    db.add(
        PasswordResetCode(
            email=email,
            code_hash=_hash_password(code),
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
            used=False,
            attempts=0,
        )
    )
    db.commit()
    return {"ok": True, "message": "Verification code sent to your email."}


def _get_valid_reset_row(db: Session, email: str, code: str) -> PasswordResetCode:
    row = (
        db.query(PasswordResetCode)
        .filter(PasswordResetCode.email == email, PasswordResetCode.used.is_(False))
        .order_by(PasswordResetCode.id.desc())
        .first()
    )
    if not row:
        raise HTTPException(status_code=400, detail="No active reset code found. Please request a new code.")
    exp = row.expires_at
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        row.used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Verification code expired. Please request a new code.")
    if (row.attempts or 0) >= 5:
        row.used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Too many incorrect attempts. Please request a new code.")
    if not _verify_password(code.strip(), row.code_hash):
        row.attempts = (row.attempts or 0) + 1
        db.commit()
        raise HTTPException(status_code=400, detail="Invalid verification code.")
    return row


@app.post("/api/auth/verify-reset-code")
def auth_verify_reset_code(body: VerifyResetCodeIn, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    _get_valid_reset_row(db, email, body.code or "")
    return {"ok": True, "message": "Identity verified. Enter your new password."}


@app.post("/api/auth/reset-password")
def auth_reset_password(body: ResetPasswordIn, db: Session = Depends(get_db)):
    email = (body.email or "").strip().lower()
    pw = (body.password or "").strip()
    confirm_pw = (body.confirm_password or "").strip()
    if pw != confirm_pw:
        raise HTTPException(status_code=400, detail="Passwords do not match.")
    _validate_password_strength(pw)

    row = _get_valid_reset_row(db, email, body.code or "")
    acc = db.query(CompanyAccount).filter(CompanyAccount.email == email).first()
    if not acc:
        raise HTTPException(status_code=404, detail="Account not found.")

    acc.password_hash = _hash_password(pw)
    row.used = True
    db.commit()
    return {"ok": True, "message": "Password reset successfully. Please sign in with your new password."}


@app.post("/api/auth/logout")
def auth_logout(response: Response):
    response.delete_cookie("gf_session")
    return {"ok": True}


# --- Tenant-Scoped Dispatch Routes ---

@app.get("/api/board")
def get_board(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = target_date or date.today().isoformat()
    sync_info = sync_calendar_feed(db, company, d, force=False)
    feed_row = _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == "calendar_feed_url").first()
    teams = _sc(db.query(Team), Team, cid).order_by(Team.id.asc()).all()
    vehicles = _sc(db.query(Vehicle), Vehicle, cid).order_by(Vehicle.id.asc()).all()
    workers = _sc(db.query(Worker), Worker, cid).order_by(Worker.id.asc()).all()
    jobs = (
        _sc(db.query(Job), Job, cid)
        .filter(Job.scheduled_date == d)
        .order_by(Job.start_minute.asc().nullslast(), Job.id.asc())
        .all()
    )
    logs = _sc(db.query(EventLog), EventLog, cid).order_by(EventLog.id.desc()).limit(25).all()
    can_undo = any(l.details and l.details.startswith("{") for l in logs)
    db_zones = [z.name for z in _sc(db.query(Zone), Zone, cid).order_by(Zone.id.asc()).all()]
    extra_zones = {t.home_zone for t in teams if t.home_zone} | {j.zone for j in jobs if j.zone}
    all_zones = db_zones + sorted(z for z in extra_zones if z not in db_zones)
    if not all_zones:
        all_zones = ["Main Area"]

    avails = {
        a.worker_id: a
        for a in _sc(db.query(WorkerAvailability), WorkerAvailability, cid).filter(WorkerAvailability.date == d).all()
    }

    def avail_str(wid: int) -> str:
        a = avails.get(wid)
        if not a:
            return ""
        parts = []
        if a.available_from is not None:
            parts.append(f"from {fmt_time(a.available_from)}")
        if a.available_until is not None:
            parts.append(f"until {fmt_time(a.available_until)}")
        return " ".join(parts) or a.note

    ws, we, bb, _ = get_schedule_settings(db, company_id=cid)
    return {
        "date": d,
        "company_name": company.company_name,
        "industry": company.industry or "landscaping",
        "industry_profile": get_industry_profile(company.industry),
        "all_industries": INDUSTRY_PROFILES,
        "needs_setup": len(teams) == 0 and len(workers) == 0 and len(vehicles) == 0,
        "can_undo": can_undo,
        "calendar_feed_url": (feed_row.value or "") if feed_row else "",
        "calendar_sync": sync_info,
        "settings": {"work_start": ws, "work_end": we, "break_buffer": bb},
        "zones": all_zones,
        "clients": [
            {
                "id": c.id,
                "name": c.name,
                "address": c.address,
                "zone": c.zone,
                "building_type": c.building_type,
                "access_code": c.access_code,
                "client_present": c.client_present,
                "default_job_type": c.default_job_type,
                "default_duration": c.default_duration,
                "default_workers": c.default_workers,
                "default_vehicle_type": c.default_vehicle_type,
                "notes": c.notes,
            }
            for c in _sc(db.query(Client), Client, cid).order_by(Client.name.asc()).all()
        ],
        "warnings": get_warnings(db, d, company_id=cid),
        "teams": [
            {
                "id": t.id,
                "name": t.name,
                "home_zone": t.home_zone,
                "delay_minutes": t.delay_minutes,
                "active": t.active,
                "packing_list": get_team_packing_list([j for j in jobs if j.assigned_team_id == t.id], industry=company.industry or "landscaping"),
                "vehicle": (
                    {
                        "id": t.vehicle.id,
                        "name": t.vehicle.name,
                        "vehicle_type": t.vehicle.vehicle_type,
                        "capacity": t.vehicle.capacity,
                        "equipment": t.vehicle.equipment,
                        "status": t.vehicle.status,
                    }
                    if t.vehicle
                    else None
                ),
                "workers": [
                    {
                        "id": w.id,
                        "name": w.name,
                        "skills": w.skills,
                        "can_drive": w.can_drive,
                        "status": w.status,
                        "team_id": w.team_id,
                        "availability": avail_str(w.id),
                    }
                    for w in t.workers
                ],
            }
            for t in teams
        ],
        "floaters": [
            {
                "id": w.id,
                "name": w.name,
                "skills": w.skills,
                "can_drive": w.can_drive,
                "status": w.status,
                "team_id": w.team_id,
                "availability": avail_str(w.id),
            }
            for w in workers
            if w.team_id is None
        ],
        "vehicles": [
            {
                "id": v.id,
                "name": v.name,
                "vehicle_type": v.vehicle_type,
                "capacity": v.capacity,
                "equipment": v.equipment,
                "status": v.status,
                "team_id": v.team.id if v.team else None,
                "team_name": v.team.name if v.team else "Unassigned",
            }
            for v in vehicles
        ],
        "jobs": [
            {
                "id": j.id,
                "client_name": j.client_name,
                "address": j.address,
                "zone": j.zone,
                "job_type": j.job_type,
                "duration_minutes": j.duration_minutes,
                "required_workers": j.required_workers,
                "required_vehicle_type": j.required_vehicle_type,
                "required_equipment": j.required_equipment,
                "required_skill": j.required_skill,
                "window_start": j.window_start,
                "window_end": j.window_end,
                "window_formatted": (
                    f"{fmt_time(j.window_start)}–{fmt_time(j.window_end)}"
                    if j.window_start is not None and j.window_end is not None
                    else ""
                ),
                "priority": j.priority,
                "scheduled_date": j.scheduled_date,
                "start_minute": j.start_minute,
                "start_formatted": fmt_time(j.start_minute),
                "end_formatted": fmt_time(j.start_minute + j.duration_minutes) if j.start_minute is not None else "",
                "assigned_team_id": j.assigned_team_id,
                "status": j.status,
                "recurrence": j.recurrence or "none",
                "building_type": j.building_type or "",
                "access_code": j.access_code or "",
                "client_present": j.client_present or "",
                "notes": j.notes or "",
            }
            for j in jobs
        ],
        "logs": [
            {
                "id": l.id,
                "created_at": l.created_at.isoformat() if l.created_at else "",
                "event_type": l.event_type,
                "description": l.description,
            }
            for l in logs
        ],
    }


@app.get("/api/routes")
def get_daily_routes(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = target_date or date.today().isoformat()
    teams = _sc(db.query(Team), Team, cid).filter(Team.active.is_(True)).order_by(Team.id.asc()).all()
    routes = []
    for t in teams:
        jobs = (
            _sc(db.query(Job), Job, cid)
            .filter(Job.assigned_team_id == t.id, Job.scheduled_date == d)
            .order_by(Job.start_minute.asc().nullslast())
            .all()
        )
        active_names = [w.name for w in t.workers if w.status == "active"]
        vname = t.vehicle.name if t.vehicle else "No Vehicle"
        packing = get_team_packing_list(jobs, industry=company.industry or "landscaping")
        lines = [
            f"{t.name} ({d}) — {vname}",
            f"Start From: {t.home_zone}",
            f"Crew: {', '.join(active_names) or 'None'}",
            f"Pack in Vehicle: {', '.join(packing) if packing else 'Standard kit only'}",
            "Stops:",
        ]
        for i, j in enumerate(jobs, 1):
            lines.append(
                f"  {i}. {fmt_time(j.start_minute)}–{fmt_time((j.start_minute or 0) + j.duration_minutes)} | {j.client_name} ({j.address}) [{j.job_type}]"
            )
            details = []
            if j.building_type:
                details.append(f"Type: {j.building_type}")
            if j.access_code:
                details.append(f"Access: {j.access_code}")
            if j.client_present:
                details.append(f"Client: {j.client_present}")
            if details:
                lines.append(f"     {' | '.join(details)}")
            if j.notes:
                lines.append(f"     Note: {j.notes}")
        if not jobs:
            lines.append("  No jobs assigned.")
        routes.append({"team_id": t.id, "team_name": t.name, "text": "\n".join(lines)})
    return {"date": d, "routes": routes}


@app.post("/api/dispatch/ai")
async def ai_dispatch(
    body: DispatchPromptIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    d = body.target_date or date.today().isoformat()
    return await process_dispatch_command(db, body.prompt, d, company_id=company.id)


@app.post("/api/rebalance")
def api_rebalance(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    d = target_date or date.today().isoformat()
    return rebalance_schedule(db, d, reason="Auto-Optimize", company_id=company.id)


@app.post("/api/undo")
def api_undo(company: CompanyAccount = Depends(get_current_company), db: Session = Depends(get_db)):
    return undo_last_change(db, company_id=company.id)


class CalendarFeedIn(BaseModel):
    feed_url: str = ""
    target_date: Optional[str] = None


@app.post("/api/integrations/calendar-feed")
def save_calendar_feed(
    body: CalendarFeedIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    url_val = (body.feed_url or "").strip()[:500]
    row = _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == "calendar_feed_url").first()
    if row:
        row.value = url_val
    else:
        db.add(AppSetting(company_id=cid, key="calendar_feed_url", value=url_val))
    db.commit()
    d = body.target_date or date.today().isoformat()
    return sync_calendar_feed(db, company, d, force=True)


@app.post("/api/integrations/calendar-sync")
def force_calendar_sync(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    d = target_date or date.today().isoformat()
    return sync_calendar_feed(db, company, d, force=True)


@app.post("/api/rain-out")
def api_rain_out(
    body: RainOutIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    from_d = body.from_date or date.today().isoformat()
    return handle_rain_out(db, from_d, body.to_date, company_id=company.id)


@app.post("/api/workers/{worker_id}/status")
def update_worker_status(
    worker_id: int,
    body: WorkerStatusIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.target_date or date.today().isoformat()
    if body.status == "sick":
        try:
            return handle_sick_call(db, worker_id, d, company_id=cid)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e))

    snap = capture_snapshot(db, target_date=d, company_id=cid)
    worker = _sc(db.query(Worker), Worker, cid).filter(Worker.id == worker_id).first()
    if not worker:
        raise HTTPException(status_code=404, detail="Worker not found")

    changes = []
    if body.status is not None:
        worker.status = body.status
        changes.append(f"status={body.status}")
    if body.team_id is not None:
        worker.team_id = body.team_id if body.team_id > 0 else None
        changes.append(f"team_id={worker.team_id}")
    if body.can_drive is not None:
        worker.can_drive = body.can_drive
        changes.append(f"can_drive={worker.can_drive}")
    if body.skills is not None:
        worker.skills = body.skills.strip() or "mowing"
        changes.append("skills updated")

    db.add(EventLog(company_id=cid, event_type="worker", description=f"Updated {worker.name} ({', '.join(changes)}).", details=snap))
    db.commit()
    return {"summary": f"Updated {worker.name} ({', '.join(changes)}).", "warnings": get_warnings(db, d, company_id=cid)}


@app.post("/api/teams/{team_id}/delay")
def update_team_delay(
    team_id: int,
    body: DelayIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    d = body.target_date or date.today().isoformat()
    try:
        return handle_team_delay(db, team_id, body.delay_minutes, d, company_id=company.id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post("/api/teams/{team_id}/active")
def set_team_active(
    team_id: int,
    body: TeamActiveIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    t = _sc(db.query(Team), Team, company.id).filter(Team.id == team_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    t.active = body.active
    db.add(EventLog(company_id=company.id, event_type="team", description=f"{'Activated' if body.active else 'Paused'} {t.name}."))
    db.commit()
    return {"ok": True, "summary": f"{'Activated' if body.active else 'Paused'} {t.name}."}


@app.post("/api/teams/auto-form")
def api_auto_form_teams(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    d = target_date or date.today().isoformat()
    return auto_form_daily_teams(db, d, company_id=company.id)


@app.post("/api/teams/{team_id}/vehicle")
def assign_team_vehicle(
    team_id: int,
    body: TeamVehicleIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.target_date or date.today().isoformat()
    snap = capture_snapshot(db, target_date=d, company_id=cid)
    team = _sc(db.query(Team), Team, cid).filter(Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    if body.vehicle_id:
        for other in _sc(db.query(Team), Team, cid).filter(Team.vehicle_id == body.vehicle_id).all():
            other.vehicle_id = None
    team.vehicle_id = body.vehicle_id if body.vehicle_id and body.vehicle_id > 0 else None
    db.flush()
    res = rebalance_schedule(db, d, reason=f"Changed vehicle for {team.name}", snap=snap, company_id=cid)
    return {"summary": f"Updated vehicle for {team.name}. {res['summary']}", "warnings": res["warnings"]}


@app.post("/api/settings")
def update_schedule_settings(
    body: ScheduleSettingsIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.target_date or date.today().isoformat()
    if body.industry:
        company.industry = body.industry.strip().lower()[:60]
    for k, val in [("work_start", body.work_start), ("work_end", body.work_end), ("break_buffer", body.break_buffer)]:
        row = _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == k).first()
        if row:
            row.value = str(val)
        else:
            db.add(AppSetting(company_id=cid, key=k, value=str(val)))
    db.commit()
    res = rebalance_schedule(db, d, reason="Updated workday hours / break buffer", company_id=cid)
    return {"summary": f"Saved workday hours ({fmt_time(body.work_start)}–{fmt_time(body.work_end)}, {body.break_buffer}m break buffer).", **res}


@app.post("/api/teams/{team_id}/start-location")
def update_team_start_location(
    team_id: int,
    body: StartLocationIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.target_date or date.today().isoformat()
    snap = capture_snapshot(db, target_date=d, company_id=cid)
    team = _sc(db.query(Team), Team, cid).filter(Team.id == team_id).first()
    if not team:
        raise HTTPException(status_code=404, detail="Team not found")
    team.home_zone = body.start_zone.strip() or "Central"
    db.flush()
    res = rebalance_schedule(db, d, reason=f"{team.name} morning start -> {team.home_zone}", snap=snap, company_id=cid)
    return {"summary": f"Set {team.name} morning start to {team.home_zone}. {res['summary']}", "warnings": res["warnings"]}


@app.post("/api/vehicles/{vehicle_id}/status")
def update_vehicle_status(
    vehicle_id: int,
    body: VehicleStatusIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    d = body.target_date or date.today().isoformat()
    try:
        return handle_vehicle_issue(db, vehicle_id, d, body.status, company_id=company.id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


def _upsert_client(db: Session, cid: int, name: str, address: str, zone: str, btype: str, access: str, present: str, jtype: str, dur: int, workers: int, vtype: str, notes: str) -> None:
    cname = name.strip()[:120]
    if not cname or cname == "New Client":
        return
    c = _sc(db.query(Client), Client, cid).filter(Client.name == cname).first()
    if c:
        c.address = (address or c.address)[:200]
        c.zone = (zone or c.zone)[:80]
        c.building_type = (btype or c.building_type)[:60]
        c.access_code = (access or c.access_code)[:120]
        c.client_present = (present or c.client_present)[:60]
        c.default_job_type = (jtype or c.default_job_type)[:60]
        c.default_duration = dur or c.default_duration
        c.default_workers = workers or c.default_workers
        c.default_vehicle_type = (vtype or c.default_vehicle_type)[:20]
        c.notes = notes or c.notes
    else:
        db.add(
            Client(
                company_id=cid,
                name=cname,
                address=(address or "TBD")[:200],
                zone=(zone or "Central")[:80],
                building_type=btype[:60],
                access_code=access[:120],
                client_present=present[:60],
                default_job_type=jtype[:60],
                default_duration=dur,
                default_workers=workers,
                default_vehicle_type=vtype[:20],
                notes=notes,
            )
        )
    db.flush()


@app.post("/api/jobs")
def create_job(
    body: JobCreateIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.scheduled_date or date.today().isoformat()
    zname = body.zone.strip() or "Central"
    if zname and not _sc(db.query(Zone), Zone, cid).filter(Zone.name == zname).first():
        z_coords = geocode_place(zname)
        db.add(Zone(company_id=cid, name=zname, lat=z_coords[0] if z_coords else None, lng=z_coords[1] if z_coords else None))
        db.flush()
    _upsert_client(
        db, cid, body.client_name, body.address, zname, body.building_type, body.access_code,
        body.client_present, body.job_type, body.duration_minutes, body.required_workers,
        body.required_vehicle_type, body.notes,
    )
    j_coords = geocode_place(body.address) or geocode_place(zname)
    return create_job_with_recurrence(
        db,
        {
            "client_name": body.client_name[:120],
            "address": body.address[:200],
            "zone": zname[:80],
            "lat": j_coords[0] if j_coords else None,
            "lng": j_coords[1] if j_coords else None,
            "job_type": body.job_type[:60],
            "duration_minutes": body.duration_minutes,
            "required_workers": body.required_workers,
            "required_vehicle_type": body.required_vehicle_type,
            "required_equipment": body.required_equipment,
            "required_skill": body.required_skill,
            "window_start": body.window_start,
            "window_end": body.window_end,
            "priority": body.priority,
            "scheduled_date": d,
            "recurrence": body.recurrence,
            "building_type": body.building_type,
            "access_code": body.access_code,
            "client_present": body.client_present,
            "notes": body.notes,
        },
        company_id=cid,
    )


@app.post("/api/jobs/plan-day")
def plan_day_from_clients(
    body: PlanDayIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.scheduled_date or date.today().isoformat()
    if not body.items:
        raise HTTPException(status_code=400, detail="Select at least one client.")

    snap = capture_snapshot(db, d, company_id=cid)
    client_ids = [it.client_id for it in body.items]
    clients_map = {c.id: c for c in _sc(db.query(Client), Client, cid).filter(Client.id.in_(client_ids)).all()}
    zones_map = {z.name.lower(): z for z in _sc(db.query(Zone), Zone, cid).all()}

    created = 0
    for it in body.items:
        c = clients_map.get(it.client_id)
        if not c:
            continue
        jtype = (it.job_type or c.default_job_type or "mowing")[:60]
        dur = max(15, it.duration_minutes or c.default_duration or 60)
        vtype = (it.required_vehicle_type or c.default_vehicle_type or "any")[:20]
        zc = zones_map.get((c.zone or "").lower())
        db.add(
            Job(
                company_id=cid,
                client_name=c.name[:120],
                address=(c.address or "TBD")[:200],
                zone=(c.zone or "Central")[:80],
                lat=zc.lat if zc else None,
                lng=zc.lng if zc else None,
                job_type=jtype,
                duration_minutes=dur,
                required_workers=c.default_workers or 3,
                required_vehicle_type=vtype,
                required_skill=jtype if jtype in ("mowing", "hedging", "tree_work", "planting", "pruning", "weeding", "cleanup") else "",
                scheduled_date=d,
                status="unassigned",
                building_type=c.building_type or "",
                access_code=c.access_code or "",
                client_present=c.client_present or "",
                notes=c.notes or "",
            )
        )
        created += 1

    db.commit()
    res = rebalance_schedule(db, d, reason=f"Planned {created} client job(s)", snap=snap, company_id=cid)
    return {"ok": True, "created": created, "summary": f"Scheduled {created} client(s) for {d}. {res['summary']}", "warnings": res["warnings"]}


@app.post("/api/jobs/bulk")
def bulk_create_jobs(
    body: BulkJobsIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.scheduled_date or date.today().isoformat()
    lines = [ln.strip() for ln in body.raw_text.splitlines() if ln.strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="Please paste at least one job line.")

    snap = capture_snapshot(db, d, company_id=cid)
    created_count = 0
    for idx, line in enumerate(lines):
        if idx == 0 and any(h in line.lower() for h in ("client_name", "client,address", "client|address")):
            continue
        if "|" in line:
            parts = [p.strip() for p in line.split("|")]
        elif "," in line:
            parts = [p.strip() for p in next(csv.reader(io.StringIO(line)))]
        else:
            parts = [line]

        cname = parts[0] if len(parts) > 0 and parts[0] else f"Client {idx + 1}"
        addr = parts[1] if len(parts) > 1 and parts[1] else "TBD"
        zname = parts[2] if len(parts) > 2 and parts[2] else "Central"
        jtype = parts[3] if len(parts) > 3 and parts[3] else "mowing"
        dur_raw = parts[4] if len(parts) > 4 else "60"
        dur_m = re.search(r"\d+", dur_raw)
        dur = int(dur_m.group(0)) if dur_m else 60
        vtype = (parts[5].lower() if len(parts) > 5 and parts[5] else "any")
        if vtype not in ("any", "truck", "van", "truck_trailer", "trailer", "dump_truck"):
            vtype = "any"
        notes = parts[6] if len(parts) > 6 else ""

        if zname and not _sc(db.query(Zone), Zone, cid).filter(Zone.name == zname).first():
            zc = geocode_place(zname)
            db.add(Zone(company_id=cid, name=zname, lat=zc[0] if zc else None, lng=zc[1] if zc else None))
            db.flush()

        _upsert_client(db, cid, cname, addr, zname, "", "", "", jtype, dur, 3, vtype, notes)
        jc = geocode_place(addr) or geocode_place(zname)
        db.add(
            Job(
                company_id=cid,
                client_name=cname[:120],
                address=addr[:200],
                zone=zname[:80],
                lat=jc[0] if jc else None,
                lng=jc[1] if jc else None,
                job_type=jtype[:60],
                duration_minutes=dur,
                required_workers=3,
                required_vehicle_type=vtype,
                required_skill=jtype if jtype in ("mowing", "hedging", "tree_work", "planting", "pruning", "weeding", "cleanup") else "",
                scheduled_date=d,
                status="unassigned",
                notes=notes,
            )
        )
        created_count += 1

    db.commit()
    res = rebalance_schedule(db, d, reason=f"Bulk imported {created_count} job(s)", snap=snap, company_id=cid)
    return {"ok": True, "created": created_count, "summary": f"Imported {created_count} job(s). {res['summary']}", "warnings": res["warnings"]}


def _pick_col(row: dict, candidates: list[str]) -> str:
    lower_map = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for cand in candidates:
        if cand in lower_map and lower_map[cand]:
            return lower_map[cand]
    for cand in candidates:
        if cand == "name":
            continue
        for k, v in lower_map.items():
            if cand in k and v:
                return v
    return ""


def _parse_any_date(raw: str, fallback: str) -> str:
    s = (raw or "").strip()
    if not s:
        return fallback
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%d/%m/%Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s[:12].strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return fallback


@app.post("/api/import/jobber")
def import_from_jobber(
    body: JobberImportIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    client_texts = [c for c in ([body.clients_csv or ""] + list(body.clients_csvs or [])) if c.strip()]
    job_texts = [j for j in ([body.jobs_csv or ""] + list(body.jobs_csvs or [])) if j.strip()]

    if not client_texts and not job_texts:
        raise HTTPException(status_code=400, detail="Please upload at least one Jobber CSV (Clients or Jobs).")

    snap = capture_snapshot(db, company_id=cid)
    today_str = date.today().isoformat()
    clients_imported = 0
    jobs_imported = 0
    skipped_duplicates = 0

    hash_row = _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == "imported_file_hashes").first()
    seen_hashes: set[str] = set(json.loads(hash_row.value)) if (hash_row and hash_row.value) else set()

    def _is_duplicate_and_record(raw_csv: str) -> bool:
        digest = hashlib.sha256(raw_csv.strip().encode("utf-8")).hexdigest()
        if digest in seen_hashes:
            return True
        seen_hashes.add(digest)
        return False

    existing_zones = {z.name.strip().lower(): z for z in _sc(db.query(Zone), Zone, cid).all()}
    existing_clients = {c.name.strip().lower(): c for c in _sc(db.query(Client), Client, cid).all()}
    existing_job_keys = {
        (j.client_name.strip().lower(), j.scheduled_date, (j.job_type or "").strip().lower())
        for j in _sc(db.query(Job), Job, cid).all()
    }

    def ensure_zone(zname: str) -> str:
        zn = ((zname or "").strip() or "Central")[:80]
        if zn.lower() not in existing_zones:
            z_obj = Zone(company_id=cid, name=zn)
            db.add(z_obj)
            existing_zones[zn.lower()] = z_obj
        return existing_zones[zn.lower()].name

    def fast_upsert_client(name: str, addr: str, zname: str, btype: str, access: str, jtype: str, dur: int, vtype: str, notes: str) -> None:
        cname = name.strip()[:120]
        if not cname:
            return
        key = cname.lower()
        c = existing_clients.get(key)
        if c:
            if addr and addr != "TBD":
                c.address = addr[:200]
            if zname:
                c.zone = zname[:80]
            if btype:
                c.building_type = btype[:60]
            if access:
                c.access_code = access[:120]
            if jtype:
                c.default_job_type = jtype[:60]
            if dur:
                c.default_duration = dur
            if vtype:
                c.default_vehicle_type = vtype[:20]
            if notes:
                c.notes = notes
        else:
            c = Client(
                company_id=cid,
                name=cname,
                address=(addr or "TBD")[:200],
                zone=zname[:80],
                building_type=btype[:60],
                access_code=access[:120],
                client_present="",
                default_job_type=jtype[:60],
                default_duration=dur,
                default_workers=3,
                default_vehicle_type=vtype[:20],
                notes=notes,
            )
            db.add(c)
            existing_clients[key] = c

    for c_csv in client_texts:
        if _is_duplicate_and_record(c_csv):
            skipped_duplicates += 1
            continue
        reader = csv.DictReader(io.StringIO(c_csv.strip().lstrip("\ufeff")))
        for row in reader:
            cname = _pick_col(row, ["client name", "company name", "name"])
            if not cname:
                fn = _pick_col(row, ["first name"])
                ln = _pick_col(row, ["last name"])
                cname = f"{fn} {ln}".strip()
            if not cname:
                continue
            addr = _pick_col(row, ["service street 1", "property street", "street 1", "billing street 1", "address", "street"])
            city = _pick_col(row, ["service city", "property city", "city", "zone", "area"])
            zname = ensure_zone(city)
            notes = _pick_col(row, ["notes", "internal notes", "instructions", "tags"])
            btype = "Commercial" if "commercial" in notes.lower() else ("HOA / Condo" if "hoa" in notes.lower() else "")
            access_m = re.search(r"((?:gate|code|pin|key|lockbox)[^,;\n]*)", notes, re.IGNORECASE)
            access_code = access_m.group(1).strip() if access_m else ""
            fast_upsert_client(cname, addr or "TBD", zname, btype, access_code, "mowing", 60, "any", notes)
            clients_imported += 1

    has_active_or_future = False
    for j_csv in job_texts:
        if _is_duplicate_and_record(j_csv):
            skipped_duplicates += 1
            continue
        reader = csv.DictReader(io.StringIO(j_csv.strip().lstrip("\ufeff")))
        for row in reader:
            cname = _pick_col(row, ["client name", "client", "customer", "company name", "name"])
            if not cname:
                continue
            addr = _pick_col(row, ["service address", "property address", "street 1", "address", "street"])
            city = _pick_col(row, ["service city", "city", "zone", "area"])
            zname = ensure_zone(city)
            title = (_pick_col(row, ["title", "job title", "line items", "service", "job type"]) or "mowing")[:60]
            tl = title.lower()
            jtype = title
            for k, mapped in [("mow", "mowing"), ("lawn", "mowing"), ("hedge", "hedging"), ("tree", "tree_work"), ("plant", "planting"), ("prun", "pruning"), ("weed", "weeding"), ("clean", "cleanup")]:
                if k in tl:
                    jtype = mapped
                    break

            dur_raw = _pick_col(row, ["duration", "hours", "minutes"])
            dur = 60
            if dur_raw:
                m_num = re.search(r"(\d+(?:\.\d+)?)", dur_raw)
                if m_num:
                    val = float(m_num.group(1))
                    dur = int(val * 60) if ("h" in dur_raw.lower() or val <= 10) else int(val)
            dur = max(15, dur)

            notes = _pick_col(row, ["instructions", "job notes", "notes", "description"])
            rec_raw = _pick_col(row, ["frequency", "recurring", "schedule"]).lower()
            rec = "none"
            for rk in ("biweekly", "bi-weekly", "weekly", "monthly", "yearly"):
                if rk in rec_raw:
                    rec = "biweekly" if "bi" in rk else rk
                    break

            j_date = _parse_any_date(_pick_col(row, ["scheduled date", "start date", "date", "visit date"]), today_str)
            is_past = j_date < today_str
            if not is_past:
                has_active_or_future = True
            vtype = "truck" if jtype in ("mowing", "tree_work", "cleanup") else "any"

            fast_upsert_client(cname, addr or "TBD", zname, "", "", jtype, dur, vtype, notes)
            j_key = (cname.strip().lower(), j_date, jtype.strip().lower())
            if j_key in existing_job_keys:
                continue
            existing_job_keys.add(j_key)
            db.add(
                Job(
                    company_id=cid,
                    client_name=cname[:120],
                    address=(addr or "TBD")[:200],
                    zone=zname[:80],
                    job_type=jtype[:60],
                    duration_minutes=dur,
                    required_workers=3,
                    required_vehicle_type=vtype,
                    required_skill=jtype if jtype in ("mowing", "hedging", "tree_work", "planting", "pruning", "weeding", "cleanup") else "",
                    scheduled_date=j_date,
                    status="completed" if is_past else "unassigned",
                    recurrence=rec,
                    notes=notes,
                )
            )
            jobs_imported += 1

    if hash_row:
        hash_row.value = json.dumps(sorted(seen_hashes))
    else:
        db.add(AppSetting(company_id=cid, key="imported_file_hashes", value=json.dumps(sorted(seen_hashes))))

    db.add(EventLog(company_id=cid, event_type="jobber_import", description=f"Imported {clients_imported} client(s) and {jobs_imported} job(s) from Jobber (skipped {skipped_duplicates} duplicate file(s)).", details=snap))
    db.commit()
    if has_active_or_future:
        rebalance_schedule(db, today_str, reason="Jobber import", snap="", company_id=cid)
    dup_note = f" (disregarded {skipped_duplicates} duplicate file(s) already imported)" if skipped_duplicates else ""
    return {
        "ok": True,
        "clients_imported": clients_imported,
        "jobs_imported": jobs_imported,
        "skipped_duplicates": skipped_duplicates,
        "summary": f"Imported {clients_imported} client(s) and {jobs_imported} job(s) from Jobber{dup_note}.",
    }


@app.post("/api/jobs/{job_id}/update")
def update_job(
    job_id: int,
    body: JobReassignIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = body.target_date or date.today().isoformat()
    snap = capture_snapshot(db, d, company_id=cid)
    job = _sc(db.query(Job), Job, cid).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if body.team_id is not None:
        job.assigned_team_id = body.team_id if body.team_id > 0 else None
        if job.assigned_team_id is None:
            job.status = "unassigned"
        elif job.status == "unassigned":
            job.status = "scheduled"
    if body.status is not None:
        job.status = body.status
    if body.duration_minutes is not None:
        job.duration_minutes = max(15, body.duration_minutes)
    if body.required_workers is not None:
        job.required_workers = max(1, body.required_workers)
    if body.required_vehicle_type is not None:
        job.required_vehicle_type = body.required_vehicle_type
    if body.priority is not None:
        job.priority = body.priority
    if body.address is not None:
        job.address = body.address
    if body.zone is not None:
        job.zone = body.zone
    if body.job_type is not None:
        job.job_type = body.job_type
    if body.access_code is not None:
        job.access_code = body.access_code
    if body.building_type is not None:
        job.building_type = body.building_type
    if body.client_present is not None:
        job.client_present = body.client_present
    if body.notes is not None:
        job.notes = body.notes

    db.add(EventLog(company_id=cid, event_type="job", description=f"Updated job {job.client_name} (status={job.status}, team_id={job.assigned_team_id}).", details=snap))
    db.commit()
    return {"ok": True, "warnings": get_warnings(db, d, company_id=cid)}


@app.post("/api/jobs/clear-day")
def clear_day_jobs(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = target_date or date.today().isoformat()
    snap = capture_snapshot(db, d, company_id=cid)
    count = _sc(db.query(Job), Job, cid).filter(Job.scheduled_date == d).delete()
    db.add(EventLog(company_id=cid, event_type="clear_day", description=f"Cleared {count} job(s) from {d}.", details=snap))
    db.commit()
    return {"ok": True, "cleared": count, "summary": f"Cleared {count} job(s) from {d}."}


@app.get("/api/feedback")
def list_feedback(company: CompanyAccount = Depends(get_current_company), db: Session = Depends(get_db)):
    rows = _sc(db.query(Feedback), Feedback, company.id).order_by(Feedback.id.desc()).limit(50).all()
    return {
        "items": [
            {
                "id": f.id,
                "created_at": f.created_at.isoformat() if f.created_at else "",
                "author": f.author,
                "category": f.category,
                "message": f.message,
                "status": f.status,
                "github_issue_url": f.github_issue_url,
            }
            for f in rows
        ]
    }


@app.post("/api/feedback")
async def submit_feedback(
    body: FeedbackIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    msg = (body.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Please enter feedback.")

    author = (body.author or "").strip() or company.email
    issue_url = ""

    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    gh_repo = os.getenv("GITHUB_REPO", "Duonder01/gardenflow-ai").strip()
    if gh_token and gh_repo:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(
                    f"https://api.github.com/repos/{gh_repo}/issues",
                    headers={
                        "Authorization": f"Bearer {gh_token}",
                        "Accept": "application/vnd.github+json",
                    },
                    json={
                        "title": f"[{body.category.upper()}] {msg[:70]}",
                        "body": f"**Company:** {company.company_name}\n**Submitted by:** {author}\n**Category:** {body.category}\n\n{msg}",
                        "labels": ["feedback"],
                    },
                )
                if r.status_code in (200, 201):
                    issue_url = r.json().get("html_url", "")
        except Exception:
            pass

    fb = Feedback(
        company_id=company.id,
        author=author[:120],
        category=body.category[:40],
        message=msg,
        status="open",
        github_issue_url=issue_url,
    )
    db.add(fb)
    db.commit()
    return {"ok": True, "id": fb.id, "github_issue_url": issue_url}


@app.post("/api/feedback/{fb_id}/resolve")
def resolve_feedback(
    fb_id: int,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    fb = _sc(db.query(Feedback), Feedback, company.id).filter(Feedback.id == fb_id).first()
    if not fb:
        raise HTTPException(status_code=404, detail="Feedback not found")
    fb.status = "resolved" if fb.status == "open" else "open"
    db.commit()
    return {"ok": True, "status": fb.status}


@app.delete("/api/jobs/{job_id}")
def delete_job(
    job_id: int,
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    d = target_date or date.today().isoformat()
    snap = capture_snapshot(db, d, company_id=cid)
    job = _sc(db.query(Job), Job, cid).filter(Job.id == job_id).first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    name = job.client_name
    db.delete(job)
    db.add(EventLog(company_id=cid, event_type="job", description=f"Deleted job: {name}.", details=snap))
    db.commit()
    return {"ok": True, "warnings": get_warnings(db, d, company_id=cid)}


@app.post("/api/setup")
def company_setup(
    body: CompanySetupIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    if not body.vehicles:
        raise HTTPException(status_code=400, detail="Please add at least one vehicle.")
    if not body.workers:
        raise HTTPException(status_code=400, detail="Please add at least one worker.")
    if body.industry:
        company.industry = body.industry.strip().lower()[:60]

    for zname in body.zones:
        zn = zname.strip()
        if zn and not _sc(db.query(Zone), Zone, cid).filter(Zone.name == zn).first():
            zc = geocode_place(zn)
            db.add(Zone(company_id=cid, name=zn, lat=zc[0] if zc else None, lng=zc[1] if zc else None))
    for t in body.teams:
        zn = t.home_zone.strip()
        if zn and not _sc(db.query(Zone), Zone, cid).filter(Zone.name == zn).first():
            zc = geocode_place(zn)
            db.add(Zone(company_id=cid, name=zn, lat=zc[0] if zc else None, lng=zc[1] if zc else None))
    db.flush()

    created_vehicles: list[Vehicle] = []
    for v in body.vehicles:
        veh = Vehicle(
            company_id=cid,
            name=v.name.strip(),
            vehicle_type=v.vehicle_type,
            capacity=v.capacity,
            equipment=v.equipment,
            status="available",
        )
        db.add(veh)
        created_vehicles.append(veh)
    db.flush()

    created_teams: list[Team] = []
    for t in body.teams:
        vid = None
        if t.vehicle_index is not None and 0 <= t.vehicle_index < len(created_vehicles):
            vid = created_vehicles[t.vehicle_index].id
        team = Team(
            company_id=cid,
            name=t.name.strip(),
            home_zone=t.home_zone.strip() or "Central",
            vehicle_id=vid,
            delay_minutes=0,
            active=True,
        )
        db.add(team)
        created_teams.append(team)
    db.flush()

    for w in body.workers:
        tid = None
        if w.team_index is not None and 0 <= w.team_index < len(created_teams):
            tid = created_teams[w.team_index].id
        db.add(
            Worker(
                company_id=cid,
                name=w.name.strip(),
                skills=w.skills.strip() or "mowing",
                can_drive=w.can_drive,
                status="active",
                team_id=tid,
            )
        )

    db.add(
        EventLog(
            company_id=cid,
            event_type="setup",
            description=f"Completed initial setup: {len(created_vehicles)} vehicle(s), {len(created_teams)} team(s), {len(body.workers)} worker(s).",
        )
    )
    db.commit()
    if not created_teams or (body.workers and all(w.team_index is None for w in body.workers)):
        auto_form_daily_teams(db, date.today().isoformat(), company_id=cid)
    return {"ok": True}


@app.post("/api/vehicles")
def add_vehicle(
    body: SetupVehicleIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    veh = Vehicle(
        company_id=company.id,
        name=body.name.strip(),
        vehicle_type=body.vehicle_type,
        capacity=body.capacity,
        equipment=body.equipment,
        status="available",
    )
    db.add(veh)
    db.add(EventLog(company_id=company.id, event_type="fleet", description=f"Added vehicle: {veh.name}"))
    db.commit()
    return {"ok": True, "id": veh.id}


@app.post("/api/teams")
def add_team(
    body: CreateTeamIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    team = Team(
        company_id=company.id,
        name=body.name.strip(),
        home_zone=body.home_zone.strip() or "Central",
        vehicle_id=body.vehicle_id,
        delay_minutes=0,
        active=True,
    )
    db.add(team)
    db.add(EventLog(company_id=company.id, event_type="team", description=f"Added team: {team.name}"))
    db.commit()
    return {"ok": True, "id": team.id}


@app.post("/api/workers")
def add_worker(
    body: CreateWorkerIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    worker = Worker(
        company_id=company.id,
        name=body.name.strip(),
        skills=body.skills.strip() or "mowing",
        can_drive=body.can_drive,
        status="active",
        team_id=body.team_id if body.team_id and body.team_id > 0 else None,
    )
    db.add(worker)
    db.add(EventLog(company_id=company.id, event_type="worker", description=f"Added worker: {worker.name}"))
    db.commit()
    return {"ok": True, "id": worker.id}


@app.delete("/api/workers/{worker_id}")
def delete_worker(
    worker_id: int,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    w = _sc(db.query(Worker), Worker, company.id).filter(Worker.id == worker_id).first()
    if not w:
        raise HTTPException(status_code=404, detail="Worker not found")
    name = w.name
    db.delete(w)
    db.add(EventLog(company_id=company.id, event_type="worker", description=f"Deleted worker: {name}"))
    db.commit()
    return {"ok": True}


@app.delete("/api/teams/{team_id}")
def delete_team(
    team_id: int,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    t = _sc(db.query(Team), Team, cid).filter(Team.id == team_id).first()
    if not t:
        raise HTTPException(status_code=404, detail="Team not found")
    name = t.name
    for w in _sc(db.query(Worker), Worker, cid).filter(Worker.team_id == team_id).all():
        w.team_id = None
    for j in _sc(db.query(Job), Job, cid).filter(Job.assigned_team_id == team_id).all():
        j.assigned_team_id = None
        if j.status != "completed":
            j.status = "unassigned"
    db.delete(t)
    db.add(EventLog(company_id=cid, event_type="team", description=f"Deleted team: {name}"))
    db.commit()
    return {"ok": True}


@app.delete("/api/vehicles/{vehicle_id}")
def delete_vehicle(
    vehicle_id: int,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    v = _sc(db.query(Vehicle), Vehicle, cid).filter(Vehicle.id == vehicle_id).first()
    if not v:
        raise HTTPException(status_code=404, detail="Vehicle not found")
    name = v.name
    for t in _sc(db.query(Team), Team, cid).filter(Team.vehicle_id == vehicle_id).all():
        t.vehicle_id = None
    db.delete(v)
    db.add(EventLog(company_id=cid, event_type="fleet", description=f"Deleted vehicle: {name}"))
    db.commit()
    return {"ok": True}


@app.delete("/api/clients/{client_id}")
def delete_client(
    client_id: int,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    c = _sc(db.query(Client), Client, company.id).filter(Client.id == client_id).first()
    if not c:
        raise HTTPException(status_code=404, detail="Client not found")
    name = c.name
    db.delete(c)
    db.add(EventLog(company_id=company.id, event_type="client", description=f"Deleted saved client: {name}"))
    db.commit()
    return {"ok": True}


@app.post("/api/zones")
def add_zone(
    body: ZoneIn,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Zone name required")
    existing = _sc(db.query(Zone), Zone, cid).filter(Zone.name == name).first()
    if existing:
        return {"ok": True, "id": existing.id, "name": existing.name}
    zc = geocode_place(name)
    z = Zone(company_id=cid, name=name, lat=zc[0] if zc else None, lng=zc[1] if zc else None)
    db.add(z)
    db.add(EventLog(company_id=cid, event_type="zone", description=f"Added service zone: {name}"))
    db.commit()
    return {"ok": True, "id": z.id, "name": z.name}


@app.delete("/api/zones")
def delete_zone(
    name: str,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    z = _sc(db.query(Zone), Zone, company.id).filter(Zone.name == name.strip()).first()
    if z:
        db.delete(z)
        db.add(EventLog(company_id=company.id, event_type="zone", description=f"Removed service zone: {name}"))
        db.commit()
    return {"ok": True}


@app.post("/api/cleanup/locations")
async def cleanup_locations(
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    return await run_location_cleanup(db, company_id=company.id)


@app.post("/api/company/clear")
def clear_company_data(
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    for tbl in (Job, Worker, Team, Vehicle, Zone, Client, EventLog):
        _sc(db.query(tbl), tbl, cid).delete()
    _sc(db.query(AppSetting), AppSetting, cid).filter(AppSetting.key == "imported_file_hashes").delete()
    db.commit()
    return {"ok": True, "message": "Cleared all company data for fresh setup."}


@app.post("/api/demo/reset")
def reset_demo(
    target_date: Optional[str] = None,
    company: CompanyAccount = Depends(get_current_company),
    db: Session = Depends(get_db),
):
    cid = company.id
    for tbl in (Job, Worker, Team, Vehicle, Zone, Client, EventLog):
        _sc(db.query(tbl), tbl, cid).delete()
    db.commit()
    seed_demo_data(db, target_date=target_date, company_id=cid, industry=company.industry or "landscaping")
    return {"ok": True, "message": "Sample data loaded."}
