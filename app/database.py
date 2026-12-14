import os
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./gardenflow.db")

# Render PostgreSQL URLs sometimes start with postgres://; SQLAlchemy 2.x requires postgresql://
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}

engine = create_engine(DATABASE_URL, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def ensure_schema_migrations() -> None:
    """Safely add new columns to existing SQLite/PostgreSQL tables without losing data."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    with engine.begin() as conn:
        if "company_accounts" in tables:
            ca_cols = {col["name"] for col in inspector.get_columns("company_accounts")}
            if "industry" not in ca_cols:
                conn.execute(text("ALTER TABLE company_accounts ADD COLUMN industry VARCHAR(60) DEFAULT 'landscaping'"))
        for tbl in ("app_settings", "zones", "clients", "vehicles", "teams", "workers", "worker_availabilities", "jobs", "event_logs", "feedbacks"):
            if tbl in tables:
                cols = {col["name"] for col in inspector.get_columns(tbl)}
                if "company_id" not in cols:
                    conn.execute(text(f"ALTER TABLE {tbl} ADD COLUMN company_id INTEGER"))
        if engine.dialect.name == "postgresql":
            for stmt in (
                "ALTER TABLE zones DROP CONSTRAINT IF EXISTS zones_name_key",
                "DROP INDEX IF EXISTS ix_zones_name",
                "ALTER TABLE vehicles DROP CONSTRAINT IF EXISTS vehicles_name_key",
                "DROP INDEX IF EXISTS ix_vehicles_name",
                "ALTER TABLE teams DROP CONSTRAINT IF EXISTS teams_name_key",
                "DROP INDEX IF EXISTS ix_teams_name",
                "ALTER TABLE app_settings DROP CONSTRAINT IF EXISTS app_settings_key_key",
            ):
                conn.execute(text(stmt))
        if "app_settings" in tables:
            as_cols = {col["name"] for col in inspector.get_columns("app_settings")}
            if "id" not in as_cols:
                if engine.dialect.name == "postgresql":
                    conn.execute(text("ALTER TABLE app_settings DROP CONSTRAINT IF EXISTS app_settings_pkey"))
                    conn.execute(text("ALTER TABLE app_settings ADD COLUMN id SERIAL PRIMARY KEY"))
                else:
                    conn.execute(text(
                        "CREATE TABLE app_settings_new ("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "company_id INTEGER REFERENCES company_accounts(id), "
                        "key VARCHAR(80) NOT NULL, "
                        "value TEXT DEFAULT '')"
                    ))
                    conn.execute(text(
                        "INSERT INTO app_settings_new (company_id, key, value) "
                        "SELECT company_id, key, value FROM app_settings"
                    ))
                    conn.execute(text("DROP TABLE app_settings"))
                    conn.execute(text("ALTER TABLE app_settings_new RENAME TO app_settings"))
        if "jobs" in tables:
            existing_cols = {col["name"] for col in inspector.get_columns("jobs")}
            new_cols = {
                "recurrence": "VARCHAR(20) DEFAULT 'none'",
                "building_type": "VARCHAR(60) DEFAULT ''",
                "access_code": "VARCHAR(120) DEFAULT ''",
                "client_present": "VARCHAR(60) DEFAULT ''",
                "external_uid": "VARCHAR(160) DEFAULT ''",
                "lat": "FLOAT",
                "lng": "FLOAT",
            }
            for col_name, col_def in new_cols.items():
                if col_name not in existing_cols:
                    conn.execute(text(f"ALTER TABLE jobs ADD COLUMN {col_name} {col_def}"))
        if "zones" in tables:
            z_cols = {col["name"] for col in inspector.get_columns("zones")}
            for col_name, col_def in {"lat": "FLOAT", "lng": "FLOAT"}.items():
                if col_name not in z_cols:
                    conn.execute(text(f"ALTER TABLE zones ADD COLUMN {col_name} {col_def}"))


def get_db():
    """FastAPI dependency that yields a database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
