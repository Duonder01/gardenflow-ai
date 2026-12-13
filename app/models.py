from datetime import datetime, timezone
from sqlalchemy import Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship
from app.database import Base


class CompanyAccount(Base):
    __tablename__ = "company_accounts"

    id = Column(Integer, primary_key=True, index=True)
    company_name = Column(String(120), nullable=False)
    email = Column(String(160), unique=True, nullable=False, index=True)
    password_hash = Column(String(256), nullable=False)
    industry = Column(String(60), default="landscaping")
    gumroad_license_key = Column(String(120), default="")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class AppSetting(Base):
    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    key = Column(String(80), nullable=False, index=True)
    value = Column(Text, default="")


class Zone(Base):
    __tablename__ = "zones"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    name = Column(String(80), nullable=False)
    lat = Column(Float, nullable=True)
    lng = Column(Float, nullable=True)


class Client(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    name = Column(String(120), nullable=False)
    address = Column(String(200), default="")
    zone = Column(String(80), default="Central")
    building_type = Column(String(60), default="")
    access_code = Column(String(120), default="")
    client_present = Column(String(60), default="")
    default_job_type = Column(String(60), default="mowing")
    default_duration = Column(Integer, default=60)
    default_workers = Column(Integer, default=3)
    default_vehicle_type = Column(String(20), default="any")
    notes = Column(Text, default="")


class Vehicle(Base):
    __tablename__ = "vehicles"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    name = Column(String(80), nullable=False)
    vehicle_type = Column(String(20), nullable=False)  # "truck", "van", "truck_trailer", "trailer", "dump_truck", etc.
    capacity = Column(Integer, default=5)
    equipment = Column(String(200), default="")
    status = Column(String(20), default="available")  # "available", "maintenance", "unavailable"

    team = relationship("Team", back_populates="vehicle", uselist=False)


class Team(Base):
    __tablename__ = "teams"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    name = Column(String(80), nullable=False)
    home_zone = Column(String(80), default="Central")
    vehicle_id = Column(Integer, ForeignKey("vehicles.id"), nullable=True)
    delay_minutes = Column(Integer, default=0)
    active = Column(Boolean, default=True)

    vehicle = relationship("Vehicle", back_populates="team")
    workers = relationship("Worker", back_populates="team")
    jobs = relationship("Job", back_populates="team", order_by="Job.start_minute")


class Worker(Base):
    __tablename__ = "workers"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    name = Column(String(80), nullable=False)
    skills = Column(String(200), default="mowing,hedging")
    can_drive = Column(Boolean, default=False)
    status = Column(String(20), default="active")  # "active", "sick", "off"
    team_id = Column(Integer, ForeignKey("teams.id"), nullable=True)

    team = relationship("Team", back_populates="workers")
    availabilities = relationship("WorkerAvailability", back_populates="worker", cascade="all, delete-orphan")


class WorkerAvailability(Base):
    __tablename__ = "worker_availabilities"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    worker_id = Column(Integer, ForeignKey("workers.id"), nullable=False)
    date = Column(String(20), nullable=False)  # YYYY-MM-DD
    available_from = Column(Integer, nullable=True)
    available_until = Column(Integer, nullable=True)
    note = Column(String(200), default="")

    worker = relationship("Worker", back_populates="availabilities")


class Job(Base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    client_name = Column(String(120), nullable=False)
    address = Column(String(200), nullable=False)
    zone = Column(String(80), default="Central")
    lat = Column(Float, nullable=True)
    lng = Column(Float, nullable=True)
    job_type = Column(String(60), default="mowing")
    duration_minutes = Column(Integer, default=60)
    required_workers = Column(Integer, default=3)
    required_vehicle_type = Column(String(20), default="any")
    required_equipment = Column(String(80), default="")
    required_skill = Column(String(80), default="")
    window_start = Column(Integer, nullable=True)
    window_end = Column(Integer, nullable=True)
    priority = Column(String(20), default="normal")
    scheduled_date = Column(String(20), nullable=False)  # YYYY-MM-DD
    start_minute = Column(Integer, nullable=True)
    assigned_team_id = Column(Integer, ForeignKey("teams.id"), nullable=True)
    status = Column(String(20), default="scheduled")
    recurrence = Column(String(20), default="none")
    building_type = Column(String(60), default="")
    access_code = Column(String(120), default="")
    client_present = Column(String(60), default="")
    external_uid = Column(String(160), default="")
    notes = Column(Text, default="")

    team = relationship("Team", back_populates="jobs")


class EventLog(Base):
    __tablename__ = "event_logs"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    event_type = Column(String(50), nullable=False)
    description = Column(Text, nullable=False)
    details = Column(Text, default="")


class Feedback(Base):
    __tablename__ = "feedbacks"

    id = Column(Integer, primary_key=True, index=True)
    company_id = Column(Integer, ForeignKey("company_accounts.id"), nullable=True, index=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    author = Column(String(120), default="")
    category = Column(String(40), default="bug")
    message = Column(Text, nullable=False)
    status = Column(String(20), default="open")
    github_issue_url = Column(String(250), default="")


class PasswordResetCode(Base):
    __tablename__ = "password_reset_codes"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String(160), nullable=False, index=True)
    code_hash = Column(String(256), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    used = Column(Boolean, default=False)
    attempts = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
