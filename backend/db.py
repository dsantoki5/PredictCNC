"""
PredictCNC Database Layer — PostgreSQL Native Engine with Automatic SQLite Fallback.
Provides PostgreSQL connection management with seamless fallback to embedded SQLite
(predictcnc.db) when PostgreSQL is unavailable, query execution, automatic schema
initialization, and seeder logic.
"""
import os
import sqlite3
import logging
import threading
from datetime import datetime, date

try:
    import psycopg2
    import psycopg2.extras
    HAS_PSYCOPG2 = True
except ImportError:
    psycopg2 = None
    HAS_PSYCOPG2 = False

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*args, **kwargs):
        pass

# Load environment variables
backend_dir = os.path.dirname(os.path.abspath(__file__))
if load_dotenv:
    load_dotenv(os.path.join(backend_dir, ".env"))

logger = logging.getLogger("predictcnc.db")

# Database Configuration (auto = PostgreSQL primary, SQLite fallback if unreachable)
DB_ENGINE_PREF = os.getenv("DB_ENGINE", "auto").strip().lower()
PG_HOST = os.getenv("PG_HOST", "localhost")
PG_PORT = int(os.getenv("PG_PORT", 5432))
PG_USER = os.getenv("PG_USER", "postgres")
PG_PASSWORD = os.getenv("PG_PASSWORD", "")
PG_DB = os.getenv("PG_DB", "predictcnc")
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", os.path.join(backend_dir, "predictcnc.db"))

_ENGINE_LOCK = threading.Lock()
_ACTIVE_ENGINE = None  # Resolved lazily to "postgres" or "sqlite"


def _connect_postgres():
    """Connects to PostgreSQL, auto-creating PG_DB if the database does not exist."""
    if not HAS_PSYCOPG2:
        raise RuntimeError("psycopg2-binary is not installed.")
    try:
        conn = psycopg2.connect(
            host=PG_HOST,
            port=PG_PORT,
            user=PG_USER,
            password=PG_PASSWORD,
            dbname=PG_DB,
            connect_timeout=2
        )
        conn.autocommit = True
        return conn
    except Exception as e:
        err_str = str(e).lower()
        if "does not exist" in err_str or f'database "{PG_DB.lower()}" does not exist' in err_str:
            try:
                root_conn = psycopg2.connect(
                    host=PG_HOST,
                    port=PG_PORT,
                    user=PG_USER,
                    password=PG_PASSWORD,
                    dbname="postgres",
                    connect_timeout=2
                )
                root_conn.autocommit = True
                with root_conn.cursor() as cur:
                    cur.execute(f'CREATE DATABASE "{PG_DB}";')
                root_conn.close()
                conn = psycopg2.connect(
                    host=PG_HOST,
                    port=PG_PORT,
                    user=PG_USER,
                    password=PG_PASSWORD,
                    dbname=PG_DB,
                    connect_timeout=2
                )
                conn.autocommit = True
                return conn
            except Exception as create_err:
                logger.error(f"Could not auto-create PostgreSQL database '{PG_DB}': {create_err}")
                raise e
        raise e


def _connect_sqlite():
    """Connects to the embedded SQLite database with FK enforcement and WAL concurrency."""
    db_dir = os.path.dirname(os.path.abspath(SQLITE_DB_PATH))
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(SQLITE_DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


def _acquire_connection():
    """
    Returns (engine_name, connection) using PostgreSQL when available,
    or falls back seamlessly to embedded SQLite if PostgreSQL is unreachable.
    """
    global _ACTIVE_ENGINE

    if _ACTIVE_ENGINE == "sqlite" or DB_ENGINE_PREF == "sqlite":
        if _ACTIVE_ENGINE is None:
            with _ENGINE_LOCK:
                if _ACTIVE_ENGINE is None:
                    _ACTIVE_ENGINE = "sqlite"
        return "sqlite", _connect_sqlite()

    if _ACTIVE_ENGINE == "postgres":
        return "postgres", _connect_postgres()

    with _ENGINE_LOCK:
        if _ACTIVE_ENGINE == "sqlite":
            return "sqlite", _connect_sqlite()
        if _ACTIVE_ENGINE == "postgres":
            return "postgres", _connect_postgres()

        if DB_ENGINE_PREF == "postgres":
            conn = _connect_postgres()
            _ACTIVE_ENGINE = "postgres"
            return "postgres", conn

        try:
            conn = _connect_postgres()
            _ACTIVE_ENGINE = "postgres"
            return "postgres", conn
        except Exception as pg_err:
            logger.warning(
                f"PostgreSQL unavailable at {PG_HOST}:{PG_PORT} ({pg_err}). "
                f"Falling back to embedded SQLite database at {SQLITE_DB_PATH}."
            )
            _ACTIVE_ENGINE = "sqlite"
            return "sqlite", _connect_sqlite()


def get_db_connection():
    """Returns an open connection to the active database engine."""
    _, conn = _acquire_connection()
    return conn


def _replace_pg_placeholders(sql):
    """Converts PostgreSQL %s parameter markers to SQLite ? outside single-quoted literals."""
    out = []
    in_single_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            out.append(ch)
            if in_single_quote and i + 1 < n and sql[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_single_quote = not in_single_quote
            i += 1
        elif not in_single_quote and ch == "%" and i + 1 < n and sql[i + 1] == "s":
            out.append("?")
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _normalize_sqlite_params(params):
    """Normalizes Python datetime/date objects into consistent ISO strings for SQLite."""
    if not params:
        return ()
    normalized = []
    for p in params:
        if isinstance(p, datetime):
            normalized.append(p.strftime("%Y-%m-%d %H:%M:%S.%f"))
        elif isinstance(p, date):
            normalized.append(p.strftime("%Y-%m-%d"))
        else:
            normalized.append(p)
    return tuple(normalized)


def query_all(sql, params=None):
    """Executes a SELECT query on the active database engine and returns a list of dicts."""
    engine, conn = _acquire_connection()
    try:
        if engine == "postgres":
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params or ())
                rows = cur.fetchall()
                return [dict(r) for r in rows]
        else:
            sqlite_sql = _replace_pg_placeholders(sql)
            sqlite_params = _normalize_sqlite_params(params)
            cur = conn.execute(sqlite_sql, sqlite_params)
            rows = cur.fetchall()
            return [dict(r) for r in rows]
    finally:
        conn.close()


def query_one(sql, params=None):
    """Executes a SELECT query and returns a single dictionary or None."""
    rows = query_all(sql, params)
    return rows[0] if rows else None


def execute_insert(sql, params=None):
    """Executes an INSERT query and returns the newly inserted row ID."""
    engine, conn = _acquire_connection()
    try:
        clean_sql = sql.strip().rstrip(";")
        if engine == "postgres":
            if " RETURNING " not in clean_sql.upper():
                clean_sql += " RETURNING id"
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(clean_sql, params or ())
                res = cur.fetchone()
                return res["id"] if res and "id" in res else None
        else:
            if clean_sql.upper().endswith(" RETURNING ID"):
                clean_sql = clean_sql[:-len(" RETURNING ID")].rstrip()
            sqlite_sql = _replace_pg_placeholders(clean_sql)
            sqlite_params = _normalize_sqlite_params(params)
            cur = conn.execute(sqlite_sql, sqlite_params)
            conn.commit()
            return cur.lastrowid
    finally:
        conn.close()


def execute_update(sql, params=None):
    """Executes an UPDATE or DELETE query and returns the affected rows count."""
    engine, conn = _acquire_connection()
    try:
        if engine == "postgres":
            with conn.cursor() as cur:
                cur.execute(sql, params or ())
                return cur.rowcount
        else:
            sqlite_sql = _replace_pg_placeholders(sql)
            sqlite_params = _normalize_sqlite_params(params)
            cur = conn.execute(sqlite_sql, sqlite_params)
            conn.commit()
            return cur.rowcount
    finally:
        conn.close()


def init_db():
    """Initializes all database tables and indices on the active engine (PostgreSQL or SQLite)."""
    engine, conn = _acquire_connection()
    pk_col = "SERIAL PRIMARY KEY" if engine == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
    try:
        statements = [
            f"""
            CREATE TABLE IF NOT EXISTS users (
                id {pk_col},
                company_name VARCHAR(150) NOT NULL,
                admin_name VARCHAR(100) NOT NULL,
                email VARCHAR(100) NOT NULL,
                username VARCHAR(50) NOT NULL UNIQUE,
                password VARCHAR(255) NOT NULL,
                role VARCHAR(50) DEFAULT 'Administrator',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """,
            f"""
            CREATE TABLE IF NOT EXISTS machines (
                id {pk_col},
                user_id INT NULL,
                machine_code VARCHAR(30) NOT NULL,
                machine_name VARCHAR(100) NOT NULL,
                department VARCHAR(100) NULL,
                manufacturer VARCHAR(100) NULL,
                installation_date DATE NULL,
                status VARCHAR(30) DEFAULT 'Pending Assessment',
                supervisor_name VARCHAR(100) NULL,
                supervisor_email VARCHAR(100) NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
            );
            """,
        ]

        if engine == "postgres":
            statements.append("ALTER TABLE machines DROP CONSTRAINT IF EXISTS machines_machine_code_key;")

        statements.extend([
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_machines_user_code ON machines (user_id, machine_code);",
            f"""
            CREATE TABLE IF NOT EXISTS predictions (
                id {pk_col},
                machine_id INT NOT NULL,
                air_temperature DOUBLE PRECISION NOT NULL,
                process_temperature DOUBLE PRECISION NOT NULL,
                rotational_speed DOUBLE PRECISION NOT NULL,
                torque DOUBLE PRECISION NOT NULL,
                tool_wear DOUBLE PRECISION NOT NULL,
                load_density DOUBLE PRECISION NULL,
                rpm_torque_interaction DOUBLE PRECISION NULL,
                temperature_difference DOUBLE PRECISION NULL,
                temperature_ratio DOUBLE PRECISION NULL,
                load_stress DOUBLE PRECISION NULL,
                prediction VARCHAR(50) NOT NULL,
                predicted_class INT DEFAULT 0,
                model_version VARCHAR(100) NULL,
                probability DOUBLE PRECISION NOT NULL,
                healthy_probability DOUBLE PRECISION NULL,
                warning_probability DOUBLE PRECISION NULL,
                critical_probability DOUBLE PRECISION NULL,
                confidence NUMERIC(5,2) NULL,
                predicted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE
            );
            """,
            f"""
            CREATE TABLE IF NOT EXISTS maintenance (
                id {pk_col},
                machine_id INT NOT NULL,
                prediction_id INT NULL,
                priority VARCHAR(20) DEFAULT 'Medium',
                status VARCHAR(20) DEFAULT 'Pending',
                remarks TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE,
                FOREIGN KEY (prediction_id) REFERENCES predictions(id) ON DELETE SET NULL
            );
            """,
            f"""
            CREATE TABLE IF NOT EXISTS notification_logs (
                id {pk_col},
                machine_id INT NOT NULL,
                recipient_email VARCHAR(150) NOT NULL,
                alert_type VARCHAR(50) NOT NULL,
                health_status VARCHAR(50) NOT NULL,
                prediction VARCHAR(255) NULL,
                delivery_status VARCHAR(50) NOT NULL,
                error_message TEXT NULL,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (machine_id) REFERENCES machines(id) ON DELETE CASCADE
            );
            """,
            f"""
            CREATE TABLE IF NOT EXISTS security_audit_logs (
                id {pk_col},
                user_id INT NULL,
                username VARCHAR(50) NULL,
                user_role VARCHAR(50) NULL,
                action VARCHAR(100) NOT NULL,
                target_resource VARCHAR(100) NULL,
                ip_address VARCHAR(50) NULL,
                status VARCHAR(20) NOT NULL,
                details TEXT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """,
        ])

        if engine == "postgres":
            with conn.cursor() as cur:
                for stmt in statements:
                    cur.execute(stmt)
        else:
            for stmt in statements:
                conn.execute(stmt)
            conn.commit()
    finally:
        conn.close()

    try:
        admin_exists = query_one("SELECT id FROM users WHERE id = 1")
        if admin_exists:
            execute_update("UPDATE machines SET user_id = 1 WHERE user_id IS NULL")
    except Exception as e:
        logger.warning(f"Orphaned machine fleet migration notice: {e}")


def seed_default_data():
    """Seeds default admin user and initial machine fleet if empty, and synchronizes admin credentials."""
    init_db()
    users_count = query_one("SELECT COUNT(*) as count FROM users")
    if not users_count or users_count["count"] == 0:
        import hashlib
        pwd_hash = hashlib.sha256("admin123".encode()).hexdigest()
        admin_id = execute_insert(
            "INSERT INTO users (company_name, admin_name, email, username, password, role) VALUES (%s, %s, %s, %s, %s, %s)",
            ("LDRP Precision Engineering", "Divya Santoki", "forldrpml456@gmail.com", "admin", pwd_hash, "Administrator")
        )

        default_machines = [
            ("CNC001", "CNC Lathe Heavy Duty", "Workshop A", "Haas", "2024-01-10", "Healthy", "Divya Santoki", "forldrpml456@gmail.com"),
            ("CNC002", "CNC 5-Axis Milling", "Workshop A", "Mazak", "2023-06-20", "Healthy", "Aarav Shah", "forldrpml456@gmail.com"),
            ("CNC003", "CNC Precision Drilling", "Workshop B", "DMG Mori", "2022-09-15", "Warning", "Divya Santoki", "forldrpml456@gmail.com"),
            ("CNC004", "CNC High-Speed Turning", "Workshop C", "Okuma", "2024-03-12", "Critical", "Aarav Shah", "forldrpml456@gmail.com"),
            ("CNC005", "CNC Surface Grinding", "Workshop B", "Makino", "2023-11-08", "Healthy", "Divya Santoki", "forldrpml456@gmail.com"),
        ]
        for code, name, dept, mfg, inst_date, status, sup_name, sup_email in default_machines:
            execute_insert(
                "INSERT INTO machines (user_id, machine_code, machine_name, department, manufacturer, installation_date, status, supervisor_name, supervisor_email) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (admin_id, code, name, dept, mfg, inst_date, status, sup_name, sup_email)
            )
        logger.info("Default seed data loaded into database.")
    else:
        import hashlib
        expected_hash = hashlib.sha256("admin123".encode()).hexdigest()
        execute_update("UPDATE users SET password = %s WHERE LOWER(username) = 'admin' AND password != %s", (expected_hash, expected_hash))


def get_active_db_info():
    """Returns metadata about the active database engine (PostgreSQL or SQLite fallback)."""
    engine = _ACTIVE_ENGINE
    if engine is None:
        engine = "sqlite" if DB_ENGINE_PREF == "sqlite" else "postgres"
    if engine == "sqlite":
        return {
            "driver": "SQLite",
            "host": "local-file",
            "database": os.path.basename(SQLITE_DB_PATH),
            "status": "Connected"
        }
    return {
        "driver": "PostgreSQL",
        "host": f"{PG_HOST}:{PG_PORT}",
        "database": PG_DB,
        "status": "Connected"
    }
