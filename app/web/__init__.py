"""Flask application factory."""
from __future__ import annotations

import logging

from flask import Flask
from flask_login import LoginManager
from werkzeug.security import generate_password_hash

from app.core import config as config_module
from app.core.config import load_config
from app.core.database import db, init_standalone_engine

logger = logging.getLogger(__name__)


def create_app(yaml_path: str | None = None) -> Flask:
    """Create and configure the Flask application."""
    cfg = load_config(yaml_path)
    config_module.config = cfg

    app = Flask(__name__, template_folder="templates", static_folder="static")

    app.config["SECRET_KEY"] = cfg.secret_key
    app.config["SQLALCHEMY_DATABASE_URI"] = cfg.db_url or "sqlite:///dev.db"
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
        "pool_recycle": 3600,
        "pool_pre_ping": True,
    }

    # Initialize Flask-SQLAlchemy
    db.init_app(app)

    # Initialize standalone engine for background jobs
    init_standalone_engine(app.config["SQLALCHEMY_DATABASE_URI"])

    # Flask-Login
    login_manager = LoginManager()
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please log in to access this page."
    login_manager.login_message_category = "warning"

    @login_manager.user_loader
    def load_user(user_id: str):
        from app.models import User
        return db.session.get(User, int(user_id))

    # Register blueprints
    from app.web.routes.auth import bp as auth_bp
    from app.web.routes.dashboard import bp as dashboard_bp
    from app.web.routes.printers import bp as printers_bp
    from app.web.routes.discovery import bp as discovery_bp
    from app.web.routes.history import bp as history_bp
    from app.web.routes.alerts import bp as alerts_bp
    from app.web.routes.api import bp as api_bp
    from app.web.routes.config import bp as config_bp
    from app.web.routes.agent_api import bp as agent_api_bp
    from app.web.routes.reports import bp as reports_bp
    from app.web.routes.help import bp as help_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(printers_bp)
    app.register_blueprint(discovery_bp)
    app.register_blueprint(history_bp)
    app.register_blueprint(alerts_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(config_bp)
    app.register_blueprint(agent_api_bp)
    app.register_blueprint(reports_bp)
    app.register_blueprint(help_bp)

    # Register error handlers
    from app.web.routes.auth import register_error_handlers
    register_error_handlers(app)

    # Jinja filter: convert UTC datetime → site local time string
    @app.template_filter("localtime")
    def localtime_filter(dt, fmt="%Y-%m-%d %H:%M"):
        from app.utils.timezone import to_local
        local = to_local(dt)
        return local.strftime(fmt) if local else ""

    # Inject removed_count into every template for the navbar badge
    @app.context_processor
    def inject_globals():
        try:
            from app.models import Printer
            count = db.session.query(Printer).filter_by(is_active=False).count()
            return {"removed_count": count}
        except Exception:
            return {"removed_count": 0}

    # Create tables, apply column migrations, and seed default admin
    with app.app_context():
        from app import models as _models  # noqa: F401
        db.create_all()
        _run_migrations()
        logger.info("Database tables verified/created.")
        _seed_admin()
        _seed_superadmin()
        _seed_offline_ticket_baseline()
        _cleanup_stuck_scans()

    logger.info("Application created. Listening on port %d", cfg.app.port)
    return app


def _run_migrations() -> None:
    """
    Apply any missing column additions to existing tables.
    Safe to run on every startup — each statement is skipped if the column
    already exists (MariaDB/MySQL ignore duplicate-column errors).
    """
    from sqlalchemy import text
    migrations = [
        # Audit log table index (table created by db.create_all, index may not exist)
        "ALTER TABLE audit_log ADD INDEX ix_audit_log_occurred_at (occurred_at)",
        "ALTER TABLE audit_log ADD INDEX ix_audit_log_action (action)",
        # Expand vendor enum to include ricoh
        "ALTER TABLE printers MODIFY COLUMN vendor ENUM('hp','brother','canon','kyocera','ricoh','generic') NOT NULL DEFAULT 'generic'",
        # Expand snmp_version enum to include v1
        "ALTER TABLE printers MODIFY COLUMN snmp_version ENUM('2c','3','1') NOT NULL DEFAULT '2c'",
        # Per-printer alert threshold overrides
        "ALTER TABLE printers ADD COLUMN supply_warn_pct SMALLINT NULL",
        "ALTER TABLE printers ADD COLUMN supply_crit_pct SMALLINT NULL",
        # Location + custom asset fields
        "ALTER TABLE printers ADD COLUMN location_id BIGINT NULL",
        "ALTER TABLE printers ADD COLUMN assigned_person VARCHAR(512) NULL",
        "ALTER TABLE printers ADD COLUMN sql_number VARCHAR(128) NULL",
        "ALTER TABLE printers ADD COLUMN assigned_computer VARCHAR(255) NULL",
        "ALTER TABLE printers ADD COLUMN phone_ext VARCHAR(32) NULL",
        "ALTER TABLE printers ADD COLUMN printer_web_username VARCHAR(255) NULL",
        "ALTER TABLE printers ADD COLUMN printer_web_password VARCHAR(512) NULL",
        # --- Remote Agent feature (v0.0.6) ---
        # Step 1: add new columns first (needed before composite unique index)
        "ALTER TABLE printers ADD COLUMN agent_id BIGINT NULL",
        "ALTER TABLE printers ADD COLUMN consecutive_misses SMALLINT NOT NULL DEFAULT 0",
        # Step 2: drop the old single-column unique index on ip_address (may already be gone)
        "ALTER TABLE printers DROP INDEX ip_address",
        # Step 3: composite unique so multiple agents can share IP schemes without collision
        "ALTER TABLE printers ADD UNIQUE KEY uq_printer_ip_agent (ip_address, agent_id)",
        # --- Reporting feature ---
        "ALTER TABLE alert_events ADD COLUMN replacement_cost DECIMAL(10,2) NULL",
        "ALTER TABLE alert_state ADD COLUMN predictive_alert_sent BOOLEAN NOT NULL DEFAULT 0",
        # --- Temp password / forced change feature (v0.0.9) ---
        "ALTER TABLE users ADD COLUMN must_change_password BOOLEAN NOT NULL DEFAULT 0",
        # --- Auto helpdesk ticket on critical (v0.0.19) ---
        "ALTER TABLE alert_state ADD COLUMN critical_ticket_sent BOOLEAN NOT NULL DEFAULT 0",
        # --- Toner Cost cartridge column (v0.0.22) ---
        "ALTER TABLE alert_events ADD COLUMN supply_description VARCHAR(255) NULL",
        # --- Super Admin role (v0.0.22) ---
        "ALTER TABLE users MODIFY COLUMN role ENUM('admin','viewer','superadmin') NOT NULL DEFAULT 'viewer'",
        # --- Supplies-under-contract flag (v0.0.25) ---
        "ALTER TABLE printers ADD COLUMN supplies_under_contract BOOLEAN NOT NULL DEFAULT 0",
        # --- Konica Minolta vendor (v0.0.28) ---
        "ALTER TABLE printers MODIFY COLUMN vendor ENUM('hp','brother','canon','kyocera','ricoh','konica','generic') NOT NULL DEFAULT 'generic'",
        # --- Lexmark vendor ---
        "ALTER TABLE printers MODIFY COLUMN vendor ENUM('hp','brother','canon','kyocera','ricoh','konica','lexmark','generic') NOT NULL DEFAULT 'generic'",
        # --- v0.0.33: long-offline tickets, serial-change confirm, keep-awake, stale-client ticket ---
        "ALTER TABLE printers ADD COLUMN offline_ticket_sent BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE printers ADD COLUMN pending_serial VARCHAR(128) NULL",
        "ALTER TABLE printers ADD COLUMN serial_alt VARCHAR(128) NULL",
        "ALTER TABLE remote_agents ADD COLUMN keep_awake BOOLEAN NOT NULL DEFAULT 1",
        "ALTER TABLE remote_agents ADD COLUMN stale_ticket_sent BOOLEAN NOT NULL DEFAULT 0",
    ]
    with db.engine.connect() as conn:
        for stmt in migrations:
            try:
                conn.execute(text(stmt))
                conn.commit()
            except Exception:
                # Column already exists / index already exists — safe to ignore
                pass

        # Migrate existing PrinterGroup rows → Location rows (one-time, skipped if locations exist)
        # Clean up ".0" decimal artifacts left by openpyxl float conversion
        try:
            conn.execute(text(
                "UPDATE printers SET phone_ext = CAST(CAST(phone_ext AS UNSIGNED) AS CHAR) "
                "WHERE phone_ext REGEXP '^[0-9]+\\.0$'"
            ))
            conn.execute(text(
                "UPDATE printers SET assigned_computer = CAST(CAST(assigned_computer AS UNSIGNED) AS CHAR) "
                "WHERE assigned_computer REGEXP '^[0-9]+\\.0$'"
            ))
            conn.commit()
        except Exception as e:
            logger.debug("Decimal cleanup migration skipped: %s", e)

        try:
            result = conn.execute(text("SELECT COUNT(*) FROM locations"))
            if result.scalar() == 0:
                conn.execute(text(
                    "INSERT IGNORE INTO locations (name, description, created_at) "
                    "SELECT name, description, created_at FROM printer_groups"
                ))
                conn.commit()
            # Copy group_id → location_id for any printers that have a group but no location
            conn.execute(text(
                "UPDATE printers p "
                "JOIN printer_groups g ON p.group_id = g.id "
                "JOIN locations l ON g.name = l.name "
                "SET p.location_id = l.id "
                "WHERE p.location_id IS NULL AND p.group_id IS NOT NULL"
            ))
            conn.commit()
        except Exception as e:
            logger.debug("Group→Location migration skipped or already done: %s", e)


def _seed_admin() -> None:
    """Create default super-admin user if no users exist."""
    from app.models import User
    if db.session.query(User).first():
        return
    admin = User(
        username="admin",
        role="superadmin",
        password_hash=generate_password_hash("admin"),
    )
    db.session.add(admin)
    db.session.commit()
    logger.info("Default super-admin user created (username: admin, password: admin)")


def _seed_superadmin() -> None:
    """
    One-time: when the Super Admin role is first introduced, promote every
    existing 'admin' account to 'superadmin' so nobody loses Factory Reset /
    Restore access on upgrade.  Guarded by a SiteSetting flag so it runs
    exactly once — admins the owner later demotes won't get re-promoted on
    the next restart.
    """
    from app.models import SiteSetting, User
    flag = db.session.get(SiteSetting, "superadmin_seed_done")
    if flag and flag.value == "1":
        return
    promoted = (
        db.session.query(User)
        .filter_by(role="admin")
        .update({"role": "superadmin"}, synchronize_session=False)
    )
    db.session.add(SiteSetting(key="superadmin_seed_done", value="1"))
    db.session.commit()
    if promoted:
        logger.info("Promoted %d existing admin(s) to super-admin (one-time migration)", promoted)


def _seed_offline_ticket_baseline() -> None:
    """
    One-time, when the long-offline review tickets are first introduced
    (v0.0.33): record the moment of the upgrade.  The automatic tickets only
    fire for outages that cross their threshold AFTER this moment, so the
    upgrade does not produce a burst of tickets for printers/clients that were
    already long gone.  (See app/alerts/offline_review.py.)
    """
    from datetime import datetime
    from app.models import SiteSetting
    try:
        row = db.session.get(SiteSetting, "offline_ticket_baseline_at")
        if row and row.value:
            return
        stamp = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        if row:
            row.value = stamp
        else:
            db.session.add(SiteSetting(key="offline_ticket_baseline_at", value=stamp))
        db.session.commit()
        logger.info("Offline-ticket baseline set to %s UTC — only outages that cross "
                    "their threshold after this point generate automatic tickets.", stamp)
    except Exception:
        db.session.rollback()
        logger.exception("Offline-ticket baseline seeding failed (non-fatal)")


def _cleanup_stuck_scans() -> None:
    """Mark any scans still 'running' as 'failed' — they were orphaned by a server restart."""
    from app.models import DiscoveryScan
    updated = db.session.query(DiscoveryScan).filter_by(status="running").update({"status": "failed"})
    if updated:
        db.session.commit()
        logger.info("Marked %d orphaned discovery scan(s) as failed.", updated)
