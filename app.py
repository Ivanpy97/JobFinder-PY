from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session
import sqlite3, os, functools, hashlib, secrets, uuid, re, smtplib, ssl
import shutil, subprocess
from threading import Event, Lock, Thread
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from werkzeug.utils import secure_filename
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args, **_kwargs):
        return False
import json
import unicodedata
import time
import webbrowser
from collections import Counter
try:
    import geonamescache
except Exception:
    geonamescache = None
try:
    import pycountry
except Exception:
    pycountry = None
try:
    from pypdf import PdfReader
except Exception:
    PdfReader = None
try:
    from docx import Document
except Exception:
    Document = None

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / ".env")
DB_PATH = APP_DIR / "jobfinder.db"
DB_BACKEND = os.environ.get("DB_BACKEND", "sqlite").strip().lower()
PRIVATE_UPLOAD_DIR = APP_DIR / "private_uploads"
PRIVATE_UPLOAD_DIR.mkdir(exist_ok=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024
# Unique per-boot token invalidates any stale browser session cookie from previous .bat runs.
SERVER_BOOT_ID = secrets.token_hex(16)
app.secret_key = os.environ.get("SECRET_KEY", "cambia-esta-clave-local") + ":" + SERVER_BOOT_ID
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

@app.before_request
def enforce_fresh_boot_session():
    if session.get("user_id") and session.get("boot_id") != SERVER_BOOT_ID:
        session.clear()

@app.after_request
def prevent_authenticated_page_cache(response):
    # Do not serve stale auth or dashboard pages from browser cache.
    if session.get("user_id") or request.endpoint in ("login", "register", "dashboard", "my_cv", "preferences"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, private"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

@app.errorhandler(413)
def handle_file_too_large(_err):
    msg = "El archivo supera el límite máximo permitido de 5 MB."
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in request.headers.get("Accept", ""):
        return jsonify({"ok": False, "error": msg}), 413
    flash(msg)
    return redirect(url_for("my_cv"))

refresh_lock = Lock()
refresh_interval_minutes = 20
refresh_scheduler_stop = Event()
refresh_progress = {"done": 0, "total": 0, "percent": 0, "message": "Sin búsquedas en curso"}
ai_rank_lock = Lock()
ai_rank_cache = {}
ai_rank_pending = {}
listing_validation_required = True
_ollama_boot_lock = Lock()
_ollama_boot_attempted = False
_ollama_service_process = None

def login_required(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        if not session.get("user_id") or session.get("boot_id") != SERVER_BOOT_ID:
            session.clear()
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapped

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 260000).hex()
    return salt, digest



class _CompatRow(dict):
    """Mapping row that also supports SQLite-style numeric indexing."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)

class _MySQLCursor:
    def __init__(self, cursor):
        self._cursor = cursor
        self.lastrowid = cursor.lastrowid
        self.rowcount = cursor.rowcount
    @staticmethod
    def _row(raw):
        if raw is None:
            return None
        values = {}
        for key, value in raw.items():
            if isinstance(value, datetime):
                value = value.strftime("%Y-%m-%d %H:%M:%S")
            values[key] = value
        return _CompatRow(values)
    def fetchone(self):
        return self._row(self._cursor.fetchone())
    def fetchall(self):
        return [self._row(row) for row in self._cursor.fetchall()]
    def __iter__(self):
        return iter(self.fetchall())

class _MySQLConnection:
    def __init__(self, connection, pymysql):
        self._connection = connection
        self._pymysql = pymysql
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
    def _sql(self, sql):
        sql = sql.strip()
        pragma = re.fullmatch(r"PRAGMA\s+table_info\((\w+)\)", sql, re.I)
        if pragma:
            table = pragma.group(1)
            return ("SELECT ORDINAL_POSITION-1 AS cid, COLUMN_NAME AS name, DATA_TYPE AS type, "
                    "IF(IS_NULLABLE='NO',1,0) AS not_null, COLUMN_DEFAULT AS dflt_value, "
                    "IF(COLUMN_KEY='PRI',1,0) AS pk FROM INFORMATION_SCHEMA.COLUMNS "
                    f"WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='{table}' ORDER BY ORDINAL_POSITION")
        if sql.upper() == "PRAGMA FOREIGN_KEYS = ON":
            return ""
        sql = re.sub(r"(app_state\s*\(\s*)key\b", r"\1`key`", sql, flags=re.I)
        sql = re.sub(r"(SELECT\s+)key(\s*,\s*value\s+FROM\s+app_state)", r"\1`key`\2", sql, flags=re.I)
        sql = re.sub(r"(WHERE\s+)key\b", r"\1`key`", sql, flags=re.I)
        sql = re.sub(r"INSERT\s+OR\s+IGNORE\s+INTO", "INSERT IGNORE INTO", sql, flags=re.I)
        sql = re.sub(r"ON\s+CONFLICT\s*\([^)]*\)\s*DO\s+UPDATE\s+SET", "ON DUPLICATE KEY UPDATE", sql, flags=re.I)
        sql = re.sub(r"\bexcluded\.(\w+)", r"VALUES(`\1`)", sql, flags=re.I)
        return sql.replace("?", "%s")
    def _run(self, sql, params=None, many=False):
        sql = self._sql(sql)
        if not sql:
            return _MySQLCursor(self._connection.cursor())
        cursor = self._connection.cursor(self._pymysql.cursors.DictCursor)
        try:
            if many:
                cursor.executemany(sql, params or [])
            elif params is None:
                cursor.execute(sql)
            else:
                cursor.execute(sql, params)
            return _MySQLCursor(cursor)
        except self._pymysql.MySQLError as exc:
            cursor.close()
            if getattr(exc, "args", [None])[0] in (1062, 1451, 1452, 1048):
                raise sqlite3.IntegrityError(str(exc)) from exc
            raise sqlite3.DatabaseError(str(exc)) from exc
    def execute(self, sql, params=None):
        return self._run(sql, params)
    def executemany(self, sql, rows):
        return self._run(sql, rows, many=True)
    def executescript(self, script):
        mysql_script = script.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGINT PRIMARY KEY AUTO_INCREMENT")
        mysql_script = re.sub(r"\bINTEGER\b", "BIGINT", mysql_script, flags=re.I)
        mysql_script = re.sub(r"\bTEXT\b", "LONGTEXT", mysql_script, flags=re.I)
        mysql_script = re.sub(r"(\w+) LONGTEXT NOT NULL UNIQUE", r"\1 VARCHAR(191) NOT NULL UNIQUE", mysql_script, flags=re.I)
        mysql_script = re.sub(r"(\w+) LONGTEXT UNIQUE", r"\1 VARCHAR(700) UNIQUE", mysql_script, flags=re.I)
        mysql_script = re.sub(r"(\w+) LONGTEXT PRIMARY KEY", r"\1 VARCHAR(191) PRIMARY KEY", mysql_script, flags=re.I)
        mysql_script = re.sub(r"(\w+) LONGTEXT DEFAULT '([^']*)'", r"\1 VARCHAR(255) DEFAULT '\2'", mysql_script, flags=re.I)
        mysql_script = re.sub(r"(\w+) LONGTEXT DEFAULT CURRENT_TIMESTAMP", r"\1 DATETIME DEFAULT CURRENT_TIMESTAMP", mysql_script, flags=re.I)
        mysql_script = re.sub(r"(CREATE TABLE IF NOT EXISTS app_state\s*\(\s*)key\b", r"\1`key`", mysql_script, flags=re.I)
        mysql_script = mysql_script.replace(");", ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;")
        for statement in mysql_script.split(";"):
            if statement.strip():
                self.execute(statement)
    def commit(self):
        self._connection.commit()
    def rollback(self):
        self._connection.rollback()
    def close(self):
        self._connection.close()

def _mysql_db():
    try:
        import pymysql
    except ImportError as exc:
        raise RuntimeError("Para usar XAMPP/MariaDB instalá PyMySQL: pip install PyMySQL") from exc
    database = os.environ.get("MYSQL_DATABASE", "jobfinder_py").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", database):
        raise RuntimeError("MYSQL_DATABASE solo puede contener letras, números y guion bajo.")
    connection = pymysql.connect(
        host=os.environ.get("MYSQL_HOST", "127.0.0.1"),
        port=int(os.environ.get("MYSQL_PORT", "3306")),
        user=os.environ.get("MYSQL_USER", "root"),
        password=os.environ.get("MYSQL_PASSWORD", ""),
        charset="utf8mb4", autocommit=False, connect_timeout=5, read_timeout=30,
        cursorclass=pymysql.cursors.DictCursor,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        connection.select_db(database)
        return _MySQLConnection(connection, pymysql)
    except Exception:
        connection.close()
        raise

class _SQLiteConnection:
    """Context manager around sqlite3.Connection that always closes on exit."""
    def __init__(self, conn):
        self._conn = conn
    def __enter__(self):
        return self._conn
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            self._conn.close()
        return False
    def __getattr__(self, name):
        return getattr(self._conn, name)

def db():
    if DB_BACKEND in ("mysql", "mariadb", "xampp"):
        return _mysql_db()
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return _SQLiteConnection(conn)

def migrate_sqlite_into_mysql_if_empty(mysql_con):
    """One-time, non-destructive import of the existing local SQLite records."""
    if DB_BACKEND not in ("mysql", "mariadb", "xampp") or not DB_PATH.exists():
        return
    if mysql_con.execute("SELECT value FROM app_state WHERE key=?", ("sqlite_import_completed",)).fetchone():
        return
    tables = ("sources", "users", "vacancies", "applications", "source_candidates",
              "user_preferences", "user_cvs", "cv_ats_history", "password_resets", "app_state")
    mysql_counts = [mysql_con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in tables]
    if any(mysql_counts):
        mysql_con.execute("INSERT INTO app_state(key,value) VALUES(?,?)", ("sqlite_import_completed", "skipped: MySQL already contains data"))
        return
    source = sqlite3.connect(DB_PATH)
    try:
        existing = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        copied = 0
        for table in tables:
            if table not in existing:
                continue
            source_columns = [row[1] for row in source.execute(f'PRAGMA table_info("{table}")')]
            target_columns = {row["name"] for row in mysql_con.execute(f"PRAGMA table_info({table})").fetchall()}
            columns = [column for column in source_columns if column in target_columns]
            if not columns:
                continue
            quoted = ",".join(f"`{column}`" for column in columns)
            rows = source.execute(f'SELECT {quoted} FROM "{table}"').fetchall()
            if rows:
                placeholders = ",".join("?" for _ in columns)
                mysql_con.executemany(f"INSERT INTO `{table}` ({quoted}) VALUES ({placeholders})", rows)
                copied += len(rows)
        mysql_con.execute("INSERT INTO app_state(key,value) VALUES(?,?)", ("sqlite_import_completed", f"imported {copied} records"))
        app.logger.info("Migrados %s registros desde jobfinder.db a MariaDB.", copied)
    finally:
        source.close()

def repair_mojibake(value):
    if not isinstance(value, str):
        return value
    markers = ("Ã", "Â", "ð", "â€", "\ufffd", "Ê\u009f")
    result = value
    for _ in range(2):
        if not any(marker in result for marker in markers):
            break
        try:
            repaired = result.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            break
        if sum(result.count(marker) for marker in markers) <= sum(repaired.count(marker) for marker in markers):
            break
        result = repaired
    return result

def fold_text(value):
    decomposed = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))

def repair_cv_word_spacing(value):
    """Join a few known CV/OCR splits that commonly break extracted job labels."""
    text = re.sub(r"\bC\s+(elular(?:es)?|omputador(?:a|as)?|erco|ctv)\b",
                  lambda match: "C" + match.group(1), str(value or ""), flags=re.I)
    return re.sub(r"\s+", " ", text).strip()

def clean_profile_list(value):
    cleaned_items = []
    for item in str(value or "").split(","):
        cleaned = repair_cv_word_spacing(item).strip(" ,.;")
        if cleaned and not _is_date_or_period_text(cleaned):
            cleaned_items.append(cleaned)
    return ", ".join(dict.fromkeys(cleaned_items))

MODALITY_OPTIONS = ("Presencial", "Híbrido", "Remota", "Medio tiempo", "Temporal")

def normalize_modalities(values):
    """Normalize old single-select values and new checkbox lists to canonical labels."""
    if isinstance(values, str):
        values = [part.strip() for part in values.split(",") if part.strip()]
    found = set()
    for value in values or []:
        key = fold_text(value).strip()
        if key in {"cualquiera", "any", ""}:
            continue
        if key in {"presencial e hibrido", "presencial/hibrido", "presencial e hibrida"}:
            found.update(("Presencial", "Híbrido"))
        elif key in {"presencial", "on-site", "onsite"}:
            found.add("Presencial")
        elif key in {"hibrido", "hybrid"}:
            found.add("Híbrido")
        elif key in {"remoto", "remota", "remote", "teletrabajo"}:
            found.add("Remota")
        elif key in {"medio tiempo", "medio-tiempo", "meditiempo", "part time", "part-time", "media jornada"}:
            found.add("Medio tiempo")
        elif key in {"temporal", "temporario", "eventual", "plazo fijo"}:
            found.add("Temporal")
    return [option for option in MODALITY_OPTIONS if option in found]

def matches_preferred_modalities(modality, description, selected):
    if not selected:
        return True
    text = fold_text(f"{modality or ''} {description or ''}")
    found_place = set()
    found_contract = set()
    if re.search(r"\b(presencial|onsite|on-site)\b", text):
        found_place.add("Presencial")
    if re.search(r"\b(hibrid[oa]s?|hybrid)\b", text):
        found_place.add("Híbrido")
    if re.search(r"\b(remot[oa]s?|remote|teletrabajo)\b", text):
        found_place.add("Remota")
    if re.search(r"\b(medio tiempo|media jornada|part[- ]time)\b", text):
        found_contract.add("Medio tiempo")
    if re.search(r"\b(temporal|temporari[oa]|eventual|plazo fijo)\b", text):
        found_contract.add("Temporal")
    selected = set(selected)
    selected_place = selected.intersection({"Presencial", "Híbrido", "Remota"})
    selected_contract = selected.intersection({"Medio tiempo", "Temporal"})
    if selected_place and found_place and not selected_place.intersection(found_place):
        return False
    if selected_contract and found_contract and not selected_contract.intersection(found_contract):
        return False
    return True

def canonical_source_url(value):
    parsed = urlparse(str(value or "").strip())
    if not parsed.hostname:
        return ""
    host = parsed.hostname.casefold().removeprefix("www.")
    path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/") or "/"
    return f"{host}{path}".casefold()

def canonical_source_name(value):
    name = fold_text(value)
    name = re.sub(r"\b(?:bolsa\s+de\s+empleo|bolsa|empleos?|trabajos?|carreras?|oportunidades|careers?|jobs?|trabaja\s+con\s+nosotros|paraguay)\b", " ", name)
    return " ".join(re.findall(r"[a-z0-9]+", name))

def find_duplicate_source(con, name="", url=""):
    url_key = canonical_source_url(url)
    name_key = canonical_source_name(name)
    for source in con.execute("SELECT id,name,url FROM sources ORDER BY id").fetchall():
        if url_key and canonical_source_url(source["url"]) == url_key:
            return source
        if name_key and canonical_source_name(source["name"]) == name_key:
            return source
    return None

def deduplicate_sources(con):
    """Merge existing duplicate source rows and keep vacancy source references intact."""
    seen_urls, seen_names = {}, {}
    for source in con.execute("SELECT * FROM sources ORDER BY id").fetchall():
        url_key = canonical_source_url(source["url"])
        name_key = canonical_source_name(source["name"])
        keep = (seen_urls.get(url_key) if url_key else None) or (seen_names.get(name_key) if name_key else None)
        if not keep:
            if url_key:
                seen_urls[url_key] = source
            if name_key:
                seen_names[name_key] = source
            continue
        for field in ("sector", "source_type", "url", "method", "frequency", "status", "notes", "last_checked"):
            if not keep[field] and source[field]:
                con.execute(f"UPDATE sources SET {field}=? WHERE id=?", (source[field], keep["id"]))
        con.execute("UPDATE vacancies SET source_id=? WHERE source_id=?", (keep["id"], source["id"]))
        con.execute("DELETE FROM sources WHERE id=?", (source["id"],))
        if url_key:
            seen_urls[url_key] = keep
        if name_key:
            seen_names[name_key] = keep

def repair_stored_text(con):
    for table, columns in (
        ("vacancies", ("title", "company", "sector", "location", "modality", "seniority", "salary", "description", "application_method", "email_subject")),
        ("sources", ("name", "sector", "source_type", "method", "status", "notes")),
        ("source_candidates", ("name", "sector", "discovery_query", "status")),
    ):
        for column in columns:
            rows = con.execute(f"SELECT id, {column} FROM {table} WHERE {column} IS NOT NULL").fetchall()
            for row in rows:
                fixed = repair_mojibake(row[column])
                if fixed != row[column]:
                    con.execute(f"UPDATE {table} SET {column}=? WHERE id=?", (fixed, row["id"]))


def init_db():
    global listing_validation_required
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS sources (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, sector TEXT,
          source_type TEXT DEFAULT 'Portal', url TEXT, method TEXT DEFAULT 'Revisión manual',
          frequency TEXT DEFAULT 'Diaria', status TEXT DEFAULT 'Pendiente de verificación',
          notes TEXT, last_checked TEXT
        );
        CREATE TABLE IF NOT EXISTS vacancies (
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, company TEXT, sector TEXT,
          location TEXT, modality TEXT, seniority TEXT, salary TEXT, description TEXT,
          published_date TEXT, expiry_date TEXT, source_id INTEGER, source_url TEXT,
          application_method TEXT DEFAULT 'No informado', application_url TEXT, email TEXT,
          email_subject TEXT, status TEXT DEFAULT 'Nueva', discovered_at TEXT, discovery_queries TEXT,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY(source_id) REFERENCES sources(id)
        );
        CREATE TABLE IF NOT EXISTS applications (
          id INTEGER PRIMARY KEY AUTOINCREMENT, vacancy_id INTEGER NOT NULL,
          applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, status TEXT NOT NULL DEFAULT 'Postulado',
          notes TEXT, FOREIGN KEY(vacancy_id) REFERENCES vacancies(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE,
          email TEXT NOT NULL UNIQUE, password_salt TEXT NOT NULL, password_hash TEXT NOT NULL,
          created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS source_candidates (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, url TEXT UNIQUE,
          sector TEXT, discovery_query TEXT, status TEXT DEFAULT 'Pendiente de revisión',
          discovered_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS user_preferences (
          user_id INTEGER PRIMARY KEY, job_titles TEXT, keywords TEXT, sectors TEXT,
          location TEXT DEFAULT 'Paraguay', modality TEXT DEFAULT 'Presencial e híbrido',
          remote_allowed INTEGER DEFAULT 0, cv_profile_hash TEXT,
          FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS user_cvs (
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL UNIQUE,
          original_name TEXT NOT NULL, stored_name TEXT NOT NULL, extracted_text TEXT,
          skills TEXT, uploaded_at TEXT DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS cv_ats_history (
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          original_name TEXT NOT NULL, score INTEGER NOT NULL, report_json TEXT NOT NULL,
          scanned_at TEXT DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS password_resets (
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          token_hash TEXT NOT NULL UNIQUE, expires_at TEXT NOT NULL,
          used INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
          FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS app_state (
          key TEXT PRIMARY KEY, value TEXT NOT NULL
        );
        """)
        migrate_sqlite_into_mysql_if_empty(con)
        ats_scale_version = con.execute("SELECT value FROM app_state WHERE key=?", ("ats_score_scale_v2",)).fetchone()
        if not ats_scale_version:
            for old_scan in con.execute("SELECT id,score,report_json FROM cv_ats_history").fetchall():
                report = json.loads(old_scan["report_json"] or "{}")
                old_score = int(old_scan["score"] or 0)
                new_score = min(100, round(old_score * 100 / 80))
                report["score"] = new_score
                con.execute("UPDATE cv_ats_history SET score=?,report_json=? WHERE id=?",
                            (new_score, json.dumps(report, ensure_ascii=False), old_scan["id"]))
            con.execute("INSERT INTO app_state(key,value) SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM app_state WHERE key=?)",
                        ("ats_score_scale_v2", "1", "ats_score_scale_v2"))
        validation_version = con.execute("SELECT value FROM app_state WHERE key=?", ("listing_validation_version",)).fetchone()
        listing_validation_required = not validation_version or validation_version[0] != "3"
        repair_stored_text(con)
        # Upgrade databases created by the first MVP without losing saved vacancies.
        app_cols = {r[1] for r in con.execute("PRAGMA table_info(applications)").fetchall()}
        if "user_id" not in app_cols:
            con.execute("ALTER TABLE applications ADD COLUMN user_id INTEGER")
        cols = {r[1] for r in con.execute("PRAGMA table_info(vacancies)").fetchall()}
        if "discovered_at" not in cols:
            con.execute("ALTER TABLE vacancies ADD COLUMN discovered_at TEXT")
        if "discovery_queries" not in cols:
            con.execute("ALTER TABLE vacancies ADD COLUMN discovery_queries TEXT")
        preference_cols = {r[1] for r in con.execute("PRAGMA table_info(user_preferences)").fetchall()}
        if "cv_profile_hash" not in preference_cols:
            con.execute("ALTER TABLE user_preferences ADD COLUMN cv_profile_hash TEXT")
        # Limpia únicamente hallazgos automáticos que no coinciden con los perfiles
        # configurados actualmente; no presupone profesiones ni sectores concretos.
        configured_roles = []
        for pref_row in con.execute("SELECT job_titles FROM user_preferences").fetchall():
            configured_roles.extend(x.strip() for x in (pref_row[0] or "").split(",") if x.strip())
        old_auto = con.execute("""SELECT v.id, v.title FROM vacancies v
            LEFT JOIN sources s ON s.id=v.source_id
            WHERE v.description LIKE 'Detectada al actualizar%'""").fetchall()
        for old in old_auto:
            if configured_roles and not any(role_title_match_score(role, old["title"]) >= 28 for role in configured_roles):
                con.execute("DELETE FROM vacancies WHERE id=?", (old["id"],))
        for name, sqltype in [("application_method", "TEXT DEFAULT 'No informado'"),
                              ("application_url", "TEXT"), ("email", "TEXT"),
                              ("email_subject", "TEXT"), ("last_verified_at", "TEXT")]:
            if name not in cols:
                con.execute(f"ALTER TABLE vacancies ADD COLUMN {name} {sqltype}")
        if con.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0:
            seed = [
              ("LinkedIn Jobs","General","Agregador","https://www.linkedin.com/jobs/","Revisión manual","Diaria","Identificado"),
              ("Computrabajo Paraguay","General","Bolsa de empleo","https://py.computrabajo.com/","Revisión manual","Diaria","Identificado"),
              ("Buscojobs Paraguay","General","Bolsa de empleo","https://www.buscojobs.com.py/","Revisión manual","Diaria","Identificado"),
              ("Indeed Paraguay","General","Agregador","https://py.indeed.com/","Revisión manual","Diaria","Identificado"),
              ("Capital Humano / Postulate","Consultora","Portal de reclutamiento","https://capitalhumano.postulate.com.py/","Portal público","Diaria","Identificado"),
              ("Tigo / Millicom","Telecomunicaciones","Portal corporativo","https://www.tigo.com.py/","Portal corporativo; localizar vacantes","Diaria","Pendiente de integración"),
              ("Personal / Núcleo","Telecomunicaciones","Portal corporativo","https://www.personal.com.py/","Portal corporativo; localizar vacantes","Diaria","Pendiente de integración"),
              ("Nestlé Paraguay","Industria","Portal corporativo","https://www.nestle.com/jobs","Portal corporativo","Diaria","Identificado"),
              ("Emplea PY / MTESS","Oficial","Portal público","https://emplea.mtess.gov.py/","Verificar URL y acceso","Diaria","Pendiente de verificación"),
              ("Fortis","Mayorista","Portal / RR. HH.","https://www.fortis.com.py/","Revisar sección laboral","Diaria","Pendiente de integración")]
            con.executemany("INSERT INTO sources(name,sector,source_type,url,method,frequency,status) VALUES(?,?,?,?,?,?,?)", seed)

        # Verified Paraguay-based career portals and company career pages (idempotent).
        company_sources = [
          ("Nissei - Oportunidades", "Retail / Tecnología", "Portal corporativo", "https://talento.nissei.com/oportunidades", "Página pública con listado de vacantes", "Diaria", "Identificado", "Portal muestra vacantes, áreas y fechas de cierre."),
          ("CentralShop - Empleos", "Retail", "Portal corporativo", "https://empleo.centralshop.com.py/", "Página pública con listado de vacantes", "Diaria", "Identificado", "Portal propio; revisar cargos administrativos, logística, comercial y marketing."),
          ("Personal - Empleos", "Telecomunicaciones", "Portal corporativo", "https://empleos.personal.com.py/", "Buscador público de vacantes", "Diaria", "Identificado", "Muestra puesto, oficina, área, publicación y vigencia."),
          ("Azeta - Trabajá con nosotros", "Grupo empresarial", "Portal corporativo", "https://www.azeta.com.py/trabaja.html", "Formulario de talento / revisión", "Diaria", "Identificado", "Grupo paraguayo con retail, medios, telecomunicaciones y finanzas."),
          ("Itaú Paraguay - Empleos", "Bancos y finanzas", "Portal corporativo", "https://www.itau.com.py/TrabajaConNosotros/Empleos", "Formulario / portal", "Diaria", "Identificado", ""),
          ("Banco Familiar - Empleos", "Bancos y finanzas", "Portal corporativo", "https://www.familiar.com.py/trabaja-con-nosotros", "Vacantes / formulario", "Diaria", "Identificado", ""),
          ("ueno - Trabajá con nosotros", "Bancos y tecnología", "Portal corporativo", "https://www.ueno.com.py/nosotros/trabaja-con-nosotros/", "Portal corporativo", "Diaria", "Identificado", ""),
          ("Bancard - Trabajá con nosotros", "Tecnología y pagos", "Portal corporativo", "https://www.bancard.com.py/trabaja-con-nosotros", "Formulario", "Diaria", "Identificado", ""),
          ("Copetrol - Trabajá con nosotros", "Industria y distribución", "Portal corporativo", "https://www.copetrol.com.py/trabaja-con-nosotros", "Formulario", "Diaria", "Identificado", ""),
          ("Areté - Trabajá con nosotros", "Supermercados", "Portal corporativo", "https://www.arete.com.py/trabaje-con-nosotros", "Formulario y CV", "Diaria", "Identificado", ""),
          ("Nestlé Paraguay - Carreras", "Industria y consumo masivo", "Portal corporativo", "https://www.nestle.com.py/trabajos", "Portal corporativo / careers", "Diaria", "Identificado", "Multinacional con presencia en Paraguay."),
          ("Sudameris - Recursos Humanos", "Bancos y finanzas", "Portal corporativo", "https://www.sudameris.com.py/institucional/recursos-humanos", "Correo de postulación", "Diaria", "Identificado", "Correo publicado: seleccion@sudameris.com.py."),
          ("Emplea PY - MTESS", "Portal oficial", "Bolsa pública", "https://emplea.mtess.gov.py/", "Portal público", "Diaria", "Identificado", "Bolsa oficial de empleo de Paraguay.")
        ]
        for row in company_sources:
            if not find_duplicate_source(con, row[0], row[3]):
                con.execute("INSERT INTO sources(name,sector,source_type,url,method,frequency,status,notes) VALUES(?,?,?,?,?,?,?,?)", row)
        deduplicate_sources(con)

        # Ensure a general Paraguay job board exists without seeding vacancies tied to any fixed profession.
        general_linkedin = (
            "LinkedIn Jobs - Paraguay", "General", "Agregador",
            "https://py.linkedin.com/jobs/search/?location=Paraguay",
            "Consulta pública / revisión", "Diaria", "Activo",
        )
        if not find_duplicate_source(con, general_linkedin[0], general_linkedin[3]):
            con.execute(
                "INSERT INTO sources(name,sector,source_type,url,method,frequency,status) VALUES(?,?,?,?,?,?,?)",
                general_linkedin,
            )
        # Rebuild preferences once when extraction/profile rules change; the saved
        # fingerprint keeps later manual edits intact until a different CV is uploaded.
        for cv_row in con.execute("SELECT user_id FROM user_cvs WHERE extracted_text IS NOT NULL"):
            sync_cv_search_profile(con, cv_row["user_id"])



@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = re.sub(r"\s+", " ", request.form.get("username", "")).strip()
        if len(username) < 2 or len(username) > 40:
            flash("Ingresá un nombre de perfil de entre 2 y 40 caracteres.")
            return render_template("auth.html", mode="register")
        try:
            with db() as con:
                if con.execute("SELECT id FROM users WHERE lower(username)=lower(?)", (username,)).fetchone():
                    flash("Ya existe un perfil con ese nombre. Elegí otro.")
                    return render_template("auth.html", mode="register")
                # Keep the existing schema compatible while creating local-only,
                # passwordless profiles with private placeholder credentials.
                email = f"local-{uuid.uuid4().hex}@jobfinder.invalid"
                salt, digest = hash_password(secrets.token_urlsafe(48))
                cur=con.execute("INSERT INTO users(username,email,password_salt,password_hash) VALUES(?,?,?,?)",
                                (username,email,salt,digest))
                con.execute("INSERT INTO user_preferences(user_id,job_titles,keywords,sectors,location,modality,remote_allowed) VALUES(?,?,?,?,?,?,?)",
                            (cur.lastrowid,"","","","","",0))
            session.clear()
            session["user_id"] = cur.lastrowid
            session["username"] = username
            session["boot_id"] = SERVER_BOOT_ID
            return redirect(url_for("onboarding"))
        except sqlite3.IntegrityError:
            flash("No se pudo crear ese perfil. Probá con otro nombre.")
    return render_template("auth.html", mode="register")

@app.route("/login", methods=["GET","POST"])
def login():
    if request.method == "GET" and request.args.get("fresh") == "1":
        session.clear()
    if request.method == "POST":
        try:
            profile_id = int(request.form.get("profile_id", ""))
        except (TypeError, ValueError):
            profile_id = 0
        with db() as con:
            user = con.execute("SELECT id,username FROM users WHERE id=?", (profile_id,)).fetchone()
        if user:
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["boot_id"] = SERVER_BOOT_ID
            return redirect(url_for("dashboard"))
        flash("Elegí un perfil disponible o crea uno nuevo.")
    with db() as con:
        users = con.execute("SELECT id,username FROM users ORDER BY lower(username),id").fetchall()
    return render_template("auth.html", mode="login", users=users, fresh_boot=(request.args.get("fresh") == "1"))

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/profile/delete", methods=["POST"])
def delete_local_profile():
    try:
        profile_id = int(request.form.get("profile_id", ""))
    except (TypeError, ValueError):
        profile_id = 0
    stored_name = None
    with db() as con:
        user = con.execute("SELECT id,username FROM users WHERE id=?", (profile_id,)).fetchone()
        if not user:
            flash("Ese perfil ya no está disponible.")
            return redirect(url_for("login"))
        cv = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?", (profile_id,)).fetchone()
        stored_name = cv["stored_name"] if cv else None
        con.execute("DELETE FROM applications WHERE user_id=?", (profile_id,))
        con.execute("DELETE FROM users WHERE id=?", (profile_id,))
        con.execute("DELETE FROM app_state WHERE key IN (?,?)",
                    (f"last_profile_refresh:{profile_id}", f"linkedin_role_cursor:{profile_id}"))
    if stored_name:
        cv_path = PRIVATE_UPLOAD_DIR / Path(stored_name).name
        if cv_path.is_file():
            cv_path.unlink()
    if session.get("user_id") == profile_id:
        session.clear()
    flash(f"Se eliminó el perfil {user['username']} con sus preferencias, postulaciones y CV.")
    return redirect(url_for("login"))

def _clear_user_ai_rank_cache(user_id):
    with ai_rank_lock:
        for k, (uid, _, _) in list(ai_rank_cache.items()):
            if uid == user_id:
                ai_rank_cache.pop(k, None)
        for k, uid in list(ai_rank_pending.items()):
            if uid == user_id:
                ai_rank_pending.pop(k, None)

@app.route("/preferences", methods=["GET","POST"])
@login_required
def preferences():
    with db() as con:
        if request.method=="POST":
            d=request.form
            cv=con.execute("SELECT extracted_text FROM user_cvs WHERE user_id=?",(session["user_id"],)).fetchone()
            profile_hash=cv_text_fingerprint(cv["extracted_text"]) if cv else None
            job_titles = clean_profile_list(d.get("job_titles"))
            keywords = clean_profile_list(d.get("keywords"))
            sectors = clean_profile_list(d.get("sectors"))
            location = (d.get("location") or "").strip()
            modality = ", ".join(normalize_modalities(d.getlist("modality")))
            remote_allowed = 1 if d.get("remote_allowed")=="on" else 0
            con.execute("""INSERT INTO user_preferences(user_id,job_titles,keywords,sectors,location,modality,remote_allowed,cv_profile_hash)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    job_titles=excluded.job_titles,
                    keywords=excluded.keywords,
                    sectors=excluded.sectors,
                    location=excluded.location,
                    modality=excluded.modality,
                    remote_allowed=excluded.remote_allowed,
                    cv_profile_hash=excluded.cv_profile_hash""",
                (session["user_id"], job_titles, keywords, sectors, location, modality, remote_allowed, profile_hash))
            _clear_user_ai_rank_cache(session["user_id"])
            start_background_refresh(session["user_id"])
            flash("Tus preferencias de búsqueda fueron guardadas y aplicadas.")
            if d.get("return_to") == "dashboard":
                return redirect(url_for("dashboard"))
            return redirect(url_for("preferences"))
        pref=sync_cv_search_profile(con,session["user_id"])
    ollama_model = local_ollama_model()
    return render_template("preferences.html", pref=pref, selected_modalities=normalize_modalities(pref["modality"] if pref else ""), ai_configured=bool(os.environ.get("OPENAI_API_KEY", "").strip() or ollama_model),
                           ai_provider="Llama local" if ollama_model else "OpenAI", preference_modal=False)

@app.route("/preferences/from-cv", methods=["POST"])
@login_required
def preferences_from_cv():
    with db() as con:
        cv = con.execute("SELECT extracted_text FROM user_cvs WHERE user_id=?", (session["user_id"],)).fetchone()
        pref = con.execute("SELECT location,modality,remote_allowed FROM user_preferences WHERE user_id=?", (session["user_id"],)).fetchone()
        if not cv or not (cv["extracted_text"] or "").strip():
            flash("Primero subí tu CV en Mi currículum para completar la búsqueda.")
            return redirect(url_for("preferences"))
        profile = build_cv_profile(cv["extracted_text"])
        profile, ai_notice = enhance_cv_profile_with_ai(cv["extracted_text"], profile)
        roles, keywords, areas = profile["roles"], profile["keywords"], profile["sectors"]
        con.execute("UPDATE user_preferences SET job_titles=?,keywords=?,sectors=?,cv_profile_hash=? WHERE user_id=?",
                    (", ".join(roles), ", ".join(keywords), ", ".join(areas), cv_text_fingerprint(cv["extracted_text"]),session["user_id"]))
    flash("Preferencias completadas desde el CV. Revisá cargos, habilidades y sectores antes de guardarlos.")
    if ai_notice:
        flash(ai_notice)
    return redirect(url_for("preferences"))


CV_ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt"}

# Structural section aliases only (never tied to any specific profession, career or skill catalog).
CV_SECTION_HEADINGS = {
    "summary": {
        "resumen", "resumen profesional", "perfil profesional", "perfil", "acerca de mi",
        "sobre mi", "about me", "summary", "professional profile", "objetivo profesional",
        "objetivo", "perfil profesional / resumen", "extracto",
    },
    "experience": {
        "experiencia", "experiencia laboral", "experiencia profesional", "trayectoria laboral",
        "trayectoria profesional", "work experience", "employment history", "historial laboral",
    },
    "education": {
        "educacion", "educacion y formacion", "formacion academica", "formacion", "estudios",
        "estudios realizados", "formacion profesional", "education", "academic background",
    },
    "skills": {
        "habilidades", "habilidades tecnicas", "habilidades blandas", "habilidades y competencias",
        "herramientas", "competencias", "conocimientos", "skills", "technical skills",
        "soft skills", "aptitudes", "tecnologias", "stack", "especialidades", "areas de dominio",
    },
    "achievements": {
        "logros", "logros destacados", "achievements", "resultados", "reconocimientos",
    },
    "other": {
        "idiomas", "languages", "referencias", "referencias laborales", "referencia laboral",
        "certificaciones", "certificaciones y cursos", "cursos", "cursos y certificaciones",
        "proyectos", "voluntariado", "publicaciones", "contacto", "datos personales",
    },
}
ALL_CV_SECTION_HEADINGS = set().union(*CV_SECTION_HEADINGS.values())

def split_cv_layout_columns(text):
    lines = []
    section_titles = {
        "perfil profesional / resumen", "perfil profesional", "resumen profesional", "acerca de mi", "sobre mi", "about me", "experiencia laboral",
        "experiencia profesional", "experiencia", "educacion", "educacion y formacion", "formacion academica", "formacion",
        "habilidades tecnicas", "habilidades blandas", "habilidades y competencias", "habilidades", "herramientas", "idiomas",
        "certificaciones y cursos", "referencia laboral", "referencias laborales", "logros destacados",
    }
    def unspace_letters(value):
        s = re.sub(r"(?<!\w)(?:[A-Za-zÁÉÍÓÚÜÑáéíóúüñ][ \t]){1,}[A-Za-zÁÉÍÓÚÜÑáéíóúüñ](?!\w)",
                   lambda match: re.sub(r"\s+", "", match.group(0)), value)
        # Fix partial kerning splits in uppercase words like "INFORM ÁT I CO S" -> "INFORMÁTICOS"
        s = re.sub(
            r"\b([A-ZÁÉÍÓÚÜÑ]{2,})(?:[ \t]+([A-ZÁÉÍÓÚÜÑ]{1,2})){2,}\b",
            lambda m: re.sub(r"[ \t]+", "", m.group(0)),
            s,
        )
        # Also normalize Canva/Illustrator kerning splits on headings (e.g. "ES TU D IO S" -> "ESTUDIOS")
        collapsed_no_spaces = re.sub(r"\s+", "", fold_text(s)).strip(": -")
        if collapsed_no_spaces in {re.sub(r"\s+", "", h) for h in ALL_CV_SECTION_HEADINGS}:
            for heading in ALL_CV_SECTION_HEADINGS:
                if re.sub(r"\s+", "", heading) == collapsed_no_spaces:
                    return heading.upper()
        return s
    raw_lines = (text or "").splitlines()
    # pypdf's layout mode aligns two columns at a recurring x-position using a
    # long whitespace gutter. Find that page-specific gutter, then read the
    # left and right columns independently instead of interleaving each row.
    gutter_ends = [match.end() for line in raw_lines
                   for match in re.finditer(r"\s{8,}", line)
                   if match.end() >= 30 and line[:match.start()].strip() and line[match.end():].strip()]
    gutter = Counter(gutter_ends).most_common(1)[0][0] if gutter_ends else None
    left_column, right_column = [], []

    def append_clean(target, value):
        cleaned = re.sub(r"\s+", " ", unspace_letters(value or "")).strip()
        if cleaned:
            target.append(cleaned)

    for raw_line in raw_lines:
        normalized_line = unspace_letters(raw_line.rstrip())
        collapsed_line = re.sub(r"\s+", " ", normalized_line).strip()
        # Keep stretched headings intact when they are not part of a row with a
        # detectable left/right column boundary.
        if fold_text(collapsed_line).strip(" :/-") in section_titles:
            append_clean(left_column, collapsed_line)
            continue
        aligned_gap = next((match for match in re.finditer(r"\s{8,}", normalized_line)
                            if gutter is not None and abs(match.end() - gutter) <= 2), None)
        if aligned_gap:
            split_at = aligned_gap.end()
            append_clean(left_column, normalized_line[:split_at])
            append_clean(right_column, normalized_line[split_at:])
        elif gutter and len(normalized_line) > gutter and not normalized_line[:gutter].strip() and normalized_line[gutter:].strip():
            # Continuation lines that belong only to the right column have a
            # blank, padded left side but no text before the gutter.
            append_clean(right_column, normalized_line[gutter:])
        else:
            append_clean(left_column, normalized_line)
    return "\n".join(left_column + right_column)

def cv_text_fingerprint(text):
    return hashlib.sha256(("cv-parser-v5\0" + (text or "")).encode("utf-8", errors="ignore")).hexdigest()

def extract_cv_text(path, extension):
    if extension == ".pdf":
        if PdfReader is None:
            raise ValueError("Falta instalar pypdf para leer PDF.")
        reader = PdfReader(str(path))
        return "\n".join(page.extract_text(extraction_mode="layout") or page.extract_text() or "" for page in reader.pages)
    if extension == ".docx":
        if Document is None:
            raise ValueError("Falta instalar python-docx para leer DOCX.")
        doc = Document(str(path))
        parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
        # Many modern Word CV templates place contact details, skills or experience inside tables.
        for table in doc.tables:
            for row in table.rows:
                cells = [re.sub(r"\s+", " ", cell.text or "").strip() for cell in row.cells]
                seen = []
                for cell in cells:
                    if cell and (not seen or seen[-1] != cell):
                        seen.append(cell)
                if seen:
                    parts.append(" | ".join(seen))
        return "\n".join(parts)
    return path.read_text(encoding="utf-8", errors="ignore")

_MONTH_PATTERN = r"(?:ene(?:ro)?|feb(?:rero)?|mar(?:zo)?|abr(?:il)?|may(?:o)?|jun(?:io)?|jul(?:io)?|ago(?:sto)?|sep(?:tiembre)?|set(?:iembre)?|oct(?:ubre)?|nov(?:iembre)?|dic(?:iembre)?|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"

def _is_date_or_period_text(value):
    """Reject date ranges, month-year labels or employment durations from roles/keywords/sectors."""
    s = fold_text(value or "").strip()
    if not s:
        return True
    if re.search(rf"\b{_MONTH_PATTERN}\b.*\b(?:19|20)\d{{2}}\b", s, re.I):
        return True
    if re.search(r"\b(?:19|20)\d{2}\s*[-–—/a]\s*(?:(?:19|20)\d{2}|actualidad|presente|present|hoy)\b", s, re.I):
        return True
    if re.fullmatch(r"(?:19|20)\d{2}", s):
        return True
    if re.fullmatch(r"\d+\s*(?:a[nñ]os?|meses?|years?|months?)(?:\s*y\s*\d+\s*meses?)?", s, re.I):
        return True
    return False

_COURSE_PLATFORMS = {
    "udemy", "coursera", "platzi", "edx", "domestika", "coderhouse",
    "linkedin learning", "crehana", "datacamp", "khan academy", "udacity",
}
_CONNECTOR_WORDS = {
    "de", "del", "la", "el", "los", "las", "en", "y", "e", "o", "u", "a", "al",
    "con", "para", "por", "sin", "sobre", "of", "in", "and", "or", "for", "to", "with", "vs", "vs.",
}
_PRESERVE_ACRONYMS = {
    "bi", "it", "ti", "qa", "sql", "kpi", "kpis", "ats", "rrhh", "sap", "erp",
    "crm", "ux", "ui", "api", "aws", "gcp", "seo", "sem", "ia", "ai", "ml",
    "dax", "etl", "b2b", "b2c", "hse", "iso", "bpm", "roi", "pos", "tps",
}
_PY_LOCATION_WORDS = {
    "paraguay", "asuncion", "central", "itaugua", "san lorenzo", "luque", "lambare",
    "fernando de la mora", "mariano roque alonso", "nemby", "villa elisa", "capiata",
    "aregua", "ypacarai", "limpio", "san antonio", "villeta", "ciudad del este",
    "encarnacion", "pedro juan caballero", "caacupe", "coronel oviedo", "villarrica",
    "concepcion", "pilar", "san bernardino", "hernandarias", "presidente franco",
    "minga guazu", "alto parana", "itapua", "cordillera", "caaguazu", "guaira",
    "amambay", "san pedro", "paraguari", "misiones", "neembucu", "boqueron",
}

def _smart_title_case(value):
    """Convert ALL-CAPS headings to clean Title Case while preserving acronyms and connectors."""
    text = re.sub(r"\s+", " ", (value or "")).strip()
    if not text:
        return ""
    letters = [c for c in text if c.isalpha()]
    if not letters or sum(1 for c in letters if c.isupper()) / len(letters) < 0.75:
        return text
    words = text.split(" ")
    out = []
    for idx, w in enumerate(words):
        bare = w.strip(".,;:-/()").lower()
        if bare in _PRESERVE_ACRONYMS:
            out.append(w.upper())
        elif idx > 0 and bare in _CONNECTOR_WORDS:
            out.append(w.lower())
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)

def _looks_like_location(value):
    s = fold_text(value or "").strip(" ,.-|·")
    if not s:
        return False
    parts = [p.strip() for p in re.split(r"\s*[-–—,|/]\s*", s) if p.strip()]
    if parts and all(p in _PY_LOCATION_WORDS for p in parts):
        return True
    return s in _PY_LOCATION_WORDS

def _split_outside_parens(text, pattern=r"\s*[,;|•·]\s*"):
    """Split text by delimiter pattern only when outside (...) so parenthesized notes stay intact."""
    parts = []
    buf = []
    depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "(":
            depth += 1
            buf.append(ch)
            i += 1
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
            i += 1
        elif depth == 0:
            m = re.match(pattern, text[i:])
            if m and m.group(0):
                parts.append("".join(buf))
                buf = []
                i += len(m.group(0))
            else:
                buf.append(ch)
                i += 1
        else:
            buf.append(ch)
            i += 1
    if buf:
        parts.append("".join(buf))
    return parts

def _clean_skill_token(raw):
    item = re.sub(r"\s+", " ", (raw or "")).strip(" .:-•·;,")
    # Remove unbalanced trailing/leading parentheses
    if item.count("(") > item.count(")"):
        item = re.sub(r"\([^)]*$", "", item).strip(" .:-•·;,")
    elif item.count(")") > item.count("("):
        item = item.replace(")", "").strip(" .:-•·;,")
    return item

_GENERIC_SINGLE_WORDS = {
    "gestion", "manejo", "control", "analisis", "desarrollo", "seguimiento",
    "evaluacion", "elaboracion", "planificacion", "coordinacion", "optimizacion",
    "organizacion", "procesamiento", "soporte", "atencion", "avanzado", "avanzada",
    "intermedio", "intermedia", "basico", "basica", "experiencia", "conocimiento",
    "conocimientos", "habilidades", "herramientas", "procesos", "proyectos", "tareas",
}
_SECOND_WORD_MODIFIERS = {
    "avanzado", "avanzada", "intermedio", "intermedia", "basico", "basica",
    "senior", "junior", "bi", "query", "marketing", "spend", "office", "studio",
    "server", "cloud", "analytics", "platform", "intelligence", "analitico",
    "analitica", "comercial", "presupuestaria", "presupuestario", "digital",
    "web", "hospitalaria", "intensivos", "auxilios", "primaria", "tecnico",
    "tecnica", "financiero", "financiera", "operativo", "operativa", "laboral",
    "contable", "tributario", "tributaria", "juridico", "juridica", "clinico", "clinica",
}

def _extract_summary_skill_anchors(text):
    """Extract comma/'y'-separated skill & tool phrases from Resumen/Perfil clauses (100% profession-agnostic)."""
    lines = [line.strip() for line in split_cv_layout_columns(text).splitlines() if line.strip()]
    summary_headings = CV_SECTION_HEADINGS["summary"]
    stop_headings = ALL_CV_SECTION_HEADINGS - summary_headings
    in_summary = False
    summary_lines = []
    for line in lines:
        norm = fold_text(line).strip(": -•·")
        if norm in summary_headings:
            in_summary = True
            continue
        if in_summary:
            if norm in stop_headings:
                break
            summary_lines.append(line)
    if not summary_lines:
        return []
    paragraph = " ".join(summary_lines)
    anchors = []
    # Match generic Spanish/English enumeration clauses in professional summaries
    clause_patterns = [
        r"(?:experiencia\s+en|manejo\s+(?:avanzado\s+)?de|dominio\s+de|conocimientos?\s+(?:en|de)|especializad[oa]\s+en|herramientas?\s+como|orientad[oa]\s+al?|skilled\s+in|proficient\s+in|experience\s+(?:in|with))\s+([^.;]+)",
    ]
    for pat in clause_patterns:
        for match in re.finditer(pat, paragraph, flags=re.I):
            clause = match.group(1)
            # Split on commas and ' y ' / ' e ' / ' and '
            for piece in re.split(r"\s*(?:,|\s+y\s+|\s+e\s+|\s+and\s+)\s*", clause, flags=re.I):
                cleaned = _clean_skill_token(re.sub(r"^(?:el|la|los|las|de|del|en|al|a\s+la|un|una)\s+", "", piece.strip(), flags=re.I))
                folded = fold_text(cleaned)
                if (
                    2 <= len(cleaned) <= 45
                    and len(cleaned.split()) <= 4
                    and not _is_date_or_period_text(cleaned)
                    and folded not in _COURSE_PLATFORMS
                    and folded not in _GENERIC_SINGLE_WORDS
                    and not re.match(r"^(?:para|mediante|con|como|hacia|sobre)\b", folded)
                ):
                    # Capitalize first letter cleanly if lowercase from mid-sentence
                    if cleaned and cleaned[0].islower():
                        cleaned = cleaned[0].upper() + cleaned[1:]
                    anchors.append(cleaned)
    seen = {}
    for a in anchors:
        k = fold_text(a)
        if k not in seen:
            seen[k] = a
    return list(seen.values())

def _split_concatenated_skill_chips(line, anchors):
    """Split a PDF skills row where visual chips were extracted with single spaces (e.g. 'Power BI SQL Power Query')."""
    text = re.sub(r"\s+", " ", line).strip(" .:-•·")
    if not text:
        return []
    # Keep short intact phrases like "Excel Avanzado" or "Gestión Presupuestaria" whole
    text_words = text.split()
    if len(text_words) == 2 and fold_text(text_words[1]) in _SECOND_WORD_MODIFIERS:
        return [text]
    if len(text_words) <= 4 and any(w.lower() in _CONNECTOR_WORDS for w in text_words[1:-1]):
        # Single prepositional phrase like "Gestión de Bases de Datos" or "Análisis de Descuentos"
        cap_after_noun = sum(
            1 for idx in range(1, len(text_words))
            if text_words[idx][:1].isupper() and text_words[idx - 1].lower() not in _CONNECTOR_WORDS
        )
        if cap_after_noun == 0:
            return [text]

    # Peel off exact anchors already confirmed in the CV summary/body (skip 1-word anchors if they'd leave a stray modifier)
    remaining = text
    found = []
    for anchor in sorted(anchors, key=len, reverse=True):
        if len(anchor) < 2:
            continue
        pat = re.compile(rf"(?<!\w){re.escape(anchor)}(?!\w)", flags=re.I)
        if pat.search(remaining):
            test_rem = pat.sub(" | ", remaining)
            leftovers = [seg.strip(" |·-•") for seg in test_rem.split("|") if seg.strip(" |·-•")]
            if any(fold_text(seg) in _SECOND_WORD_MODIFIERS or re.match(r"^(?:de|del|en|y|e|a)\b", fold_text(seg)) for seg in leftovers):
                continue
            found.append(anchor)
            remaining = test_rem

    segments = [seg.strip(" |·-•") for seg in remaining.split("|") if seg.strip(" |·-•")]
    for seg in segments:
        words = seg.split()
        if len(words) == 2:
            w0_low, w1_low = fold_text(words[0]), fold_text(words[1])
            if (
                words[0][:1].isupper()
                and words[1][:1].isupper()
                and w1_low not in _SECOND_WORD_MODIFIERS
                and w0_low not in _GENERIC_SINGLE_WORDS
                and w0_low not in _CONNECTOR_WORDS
                and w1_low not in _CONNECTOR_WORDS
                and not (w0_low == "power" and w1_low in {"bi", "query", "automate", "apps"})
                and not (w0_low == "trade" and w1_low in {"marketing", "spend"})
            ):
                found.extend(words)
                continue
            found.append(seg)
            continue
        if len(words) <= 3:
            found.append(seg)
            continue
        chunks = []
        current = [words[0]]
        for w in words[1:]:
            prev = current[-1]
            prev_low = fold_text(prev.strip(".,"))
            w_low = fold_text(w.strip(".,"))
            if w_low in _CONNECTOR_WORDS or prev_low in _CONNECTOR_WORDS:
                current.append(w)
                continue
            has_connector = any(fold_text(cw.strip(".,")) in _CONNECTOR_WORDS for cw in current)
            is_new_cap = w[:1].isupper()
            if is_new_cap and (has_connector or len(current) >= 2) and w_low not in _SECOND_WORD_MODIFIERS:
                chunks.append(" ".join(current))
                current = [w]
            else:
                current.append(w)
        if current:
            chunks.append(" ".join(current))
        found.extend(chunks)
    return found

def _extract_dynamic_cv_skills_section(text):
    """Extract skills directly from the CV's own sections so ANY profession works with zero fixed catalogs."""
    lines = [line.strip() for line in split_cv_layout_columns(text).splitlines() if line.strip()]
    skill_headings = CV_SECTION_HEADINGS["skills"]
    stop_headings = ALL_CV_SECTION_HEADINGS - skill_headings
    anchors = _extract_summary_skill_anchors(text)
    in_section = False
    raw_items = []

    def add_token(candidate):
        item = _clean_skill_token(candidate)
        norm_item = fold_text(item)
        if (
            2 <= len(item) <= 50
            and len(item.split()) <= 5
            and not re.fullmatch(r"[\d\s.%/-]+", item)
            and not _is_date_or_period_text(item)
            and norm_item not in _COURSE_PLATFORMS
            and not _looks_like_location(item)
        ):
            raw_items.append(item)

    def collect_skill_tokens(fragment):
        if re.search(r"@|https?://|linkedin\.com|\+?\d[\d\s().-]{7,}\d", fragment, re.I):
            return
        cleaned = re.sub(r"^[•·▪▸\-–—*]\s*", "", fragment).strip()
        # Strip leading category labels like "Herramientas: Power BI, SQL"
        cat_match = re.match(r"^([^:]{2,30}):\s*(.+)$", cleaned)
        if cat_match and len(cat_match.group(1).split()) <= 4:
            cleaned = cat_match.group(2).strip()
        has_explicit_delimiters = bool(re.search(r"[,;|•·]|\s{2,}", cleaned))
        for piece in _split_outside_parens(cleaned, r"\s*(?:\s{2,}|[,;|•·])\s*"):
            piece = piece.strip()
            if not piece:
                continue
            words = piece.split()
            if not has_explicit_delimiters and len(words) >= 2:
                for sub in _split_concatenated_skill_chips(piece, anchors):
                    add_token(sub)
            else:
                add_token(piece)

    for line in lines:
        norm = fold_text(line).strip(": -•·")
        if norm in skill_headings:
            in_section = True
            continue
        inline_match = re.match(r"^([^:|]{3,40})\s*[:|]\s*(.+)$", line)
        if inline_match and fold_text(inline_match.group(1)).strip(": -•·") in skill_headings:
            in_section = True
            collect_skill_tokens(inline_match.group(2))
            continue
        if in_section:
            if norm in stop_headings:
                in_section = False
                continue
            collect_skill_tokens(line)
            if len(raw_items) >= 45:
                break

    # Also append summary anchors not yet captured so key tools from Resumen are never missed
    for anchor in anchors:
        add_token(anchor)

    seen = {}
    for item in raw_items:
        key = fold_text(item)
        if key not in seen:
            seen[key] = item
    return list(seen.values())

def detect_cv_skills(text):
    """100% dynamic skill extraction grounded solely in the uploaded CV text."""
    normalized_text = split_cv_layout_columns(text)
    return _extract_dynamic_cv_skills_section(normalized_text)[:40]

def suggest_cv_search_profile(text, skills=None):
    profile = build_cv_profile(text, skills)
    return profile["roles"], profile["keywords"], profile["sectors"]

def _clean_role_candidate(line):
    """Strip date ranges and trailing company separators to obtain a clean role title from an experience line."""
    text = re.sub(r"\s+", " ", (line or "")).strip(" •·▪▸-–—*\t|")
    # Remove trailing date ranges like "(2021 - Actualidad)" or "2020 - 2023" or "ene 2021 - dic 2023"
    text = re.sub(
        r"\s*(?:\(|\[)?\b(?:(?:ene|feb|mar|abr|may|jun|jul|ago|sep|oct|nov|dic)[a-z]*\.?\s*)?(?:19|20)\d{2}\s*(?:[-–—/]|a|al|to)\s*(?:actualidad|presente|present|hoy|(?:(?:ene|feb|mar|abr|may|jun|jul|ago|sep|oct|nov|dic)[a-z]*\.?\s*)?(?:19|20)\d{2})(?:\)|\])?\s*$",
        "", text, flags=re.I,
    ).strip(" -–—|,;·")
    # Remove standalone duration suffixes like "(3 años)" or "2 años y 4 meses"
    text = re.sub(r"\s*(?:\()?\b\d+\s*(?:a[nñ]os?|meses?|years?|months?)\b(?:\s*y\s*\d+\s*meses?)?(?:\))?\s*$", "", text, flags=re.I).strip(" -–—|,;·")
    # If formatted as "Cargo - Empresa" or "Cargo | Empresa", keep the role side
    for sep in (" - ", " – ", " — ", " | "):
        if sep in text:
            left = text.split(sep, 1)[0].strip()
            if 3 <= len(left) <= 75:
                text = left
                break
    return text.strip(" -–—|,;·:")

def _derive_dynamic_sectors_from_cv(roles, education, summary_anchors=None, excluded_names=None):
    """Derive broad area/sector labels directly from the CV's own roles, education and summary, with no fixed profession catalog."""
    sectors = []
    excluded = {fold_text(x) for x in (excluded_names or []) if x}
    strip_prefixes = re.compile(
        r"^(?:licenciatura|licenciado|licenciada|lic\.|ingenier[ií]a|ingeniero|ingeniera|ing\.|"
        r"tecnicatura|t[eé]cnico\s+superior|t[eé]cnica\s+superior|t[eé]cnico|t[eé]cnica|"
        r"profesorado|bachillerato(?:\s+t[eé]cnico)?|maestr[ií]a|posgrado|especializaci[oó]n|"
        r"diplomado|doctorado|carrera|t[ií]tulo|curso)\s+(?:en|de)\s+",
        re.I,
    )
    def add_sector(val):
        cleaned = _smart_title_case((val or "").strip(" .,-:"))
        key = fold_text(cleaned)
        if (
            3 <= len(cleaned) <= 55
            and key not in excluded
            and not _looks_like_location(cleaned)
            and not _is_date_or_period_text(cleaned)
            and key not in {fold_text(s) for s in sectors}
        ):
            sectors.append(cleaned)

    if education:
        first_edu = education.split(" · ")[0].split(" - ")[0].strip()
        field = strip_prefixes.sub("", first_edu).strip(" .,-:")
        add_sector(field)

    # Prefer broad domain phrases explicitly mentioned in the CV summary (e.g. "Business Intelligence", "Análisis Comercial", "Trade Marketing")
    for anchor in (summary_anchors or [])[:4]:
        if len(anchor.split()) >= 2:
            add_sector(anchor)
        if len(sectors) >= 4:
            return sectors[:4]

    for role in roles[:4]:
        cleaned = re.sub(
            r"^(?:analista|asistente|auxiliar(?:\s+administrativ[oa])?|especialista|coordinador[a]?|encargad[oa]|jefe|jefa|"
            r"gerente|director[a]?|supervisor[a]?|t[eé]cnic[oa]|consultor[a]?|asesor[a]?|ejecutiv[oa]|"
            r"operador[a]?|instructor[a]?|senior|junior|sr\.?|jr\.?)\s+(?:de|en|del|de\s+la)\s+",
            "", role, flags=re.I,
        ).strip(" .,-:")
        cleaned = re.sub(r"\s+(?:analyst|specialist|manager|coordinator|assistant|engineer|developer|lead)$", "", cleaned, flags=re.I).strip(" .,-:")
        add_sector(cleaned)
        if len(sectors) >= 4:
            break
    return sectors[:4]

def build_cv_profile(text, skills=None):
    """Build a 100% CV-driven search profile (roles, experience roles, skills, education, sectors) for ANY profession."""
    lines = [
        repair_cv_word_spacing(re.sub(r"\s+", " ", line).strip(" |·-\t"))
        for line in split_cv_layout_columns(text).splitlines()
        if line.strip()
    ]
    extracted_skills = list(skills if skills is not None else detect_cv_skills(text))
    keywords = list(dict.fromkeys(extracted_skills))[:40]
    summary_anchors = _extract_summary_skill_anchors(text)

    # 1. Dynamic Education extraction directly from the CV's own Education/Formación section
    education = ""
    edu_start = next((i for i, line in enumerate(lines) if fold_text(line).strip(": -") in CV_SECTION_HEADINGS["education"]), None)
    if edu_start is not None:
        edu_pieces = []
        for line in lines[edu_start + 1:edu_start + 12]:
            norm = fold_text(line).strip(": -")
            if norm in ALL_CV_SECTION_HEADINGS:
                break
            if re.search(r"@|https?://|linkedin\.com", line, re.I) or (
                re.search(r"(?:\+?\d[\d\s().-]{7,}\d)", line) and not re.search(r"\b(?:19|20)\d{2}\b", line)
            ):
                continue
            cleaned = line.lstrip("•·▪▸-–—* ").strip()
            is_only_date = bool(re.fullmatch(rf"(?:{_MONTH_PATTERN}\s*)?(?:19|20)\d{{2}}(?:\s*[-–—/a]\s*(?:(?:{_MONTH_PATTERN}\s*)?(?:19|20)\d{{2}}|actualidad|presente))?", fold_text(cleaned), re.I))
            if cleaned and len(cleaned) <= 130 and not is_only_date:
                edu_pieces.append(_smart_title_case(cleaned))
            if len(edu_pieces) >= 2:
                break
        education = " · ".join(edu_pieces)

    # 2. Dynamic Experience roles directly from the CV's own Experience section (no fixed profession list)
    experience_roles = []
    employer_lines = set()
    exp_start = next((i for i, line in enumerate(lines) if fold_text(line).strip(": -") in CV_SECTION_HEADINGS["experience"]), None)
    if exp_start is not None:
        stop_after_exp = ALL_CV_SECTION_HEADINGS - CV_SECTION_HEADINGS["experience"]
        exp_lines = []
        for line in lines[exp_start + 1:exp_start + 160]:
            norm = fold_text(line).strip(": -")
            if norm in stop_after_exp:
                break
            exp_lines.append(line)

        def add_exp_role(raw_line):
            # Split compound role headings like "TRADE MARKETING ANALYST | SALES ANALYST"
            pieces = re.split(r"\s*[|]\s*", raw_line)
            for piece in pieces:
                candidate = _smart_title_case(_clean_role_candidate(piece))
                if (
                    3 <= len(candidate) <= 75
                    and not re.fullmatch(r"[\d\s\-–—/().]+", candidate)
                    and not _is_date_or_period_text(candidate)
                    and not _looks_like_location(candidate)
                    and fold_text(candidate) not in employer_lines
                    and fold_text(candidate) not in {fold_text(r) for r in experience_roles}
                ):
                    experience_roles.append(candidate)

        # Pass A: detect 3-line pattern (Role -> Date range -> Employer/City -> Bullets)
        date_indices = set()
        for idx, line in enumerate(exp_lines):
            if _is_date_or_period_text(line):
                date_indices.add(idx)
                if idx + 1 < len(exp_lines) and not exp_lines[idx + 1].startswith(("•", "·", "▪", "▸", "-", "–", "—", "*")):
                    # The line right after a standalone date range (before bullets) is typically Employer - City
                    emp = _clean_role_candidate(exp_lines[idx + 1])
                    employer_lines.add(fold_text(exp_lines[idx + 1]))
                    if emp:
                        employer_lines.add(fold_text(emp))

        for idx, line in enumerate(exp_lines):
            if line.startswith(("•", "·", "▪", "▸", "-", "–", "—", "*")):
                continue
            if re.search(r"@|https?://|linkedin\.com", line, re.I):
                continue
            if idx in date_indices or fold_text(line) in employer_lines:
                continue
            next_is_date = (idx + 1) in date_indices
            has_date_or_dur = bool(re.search(r"(?:19|20)\d{2}|actualidad|presente|\b\d+\s*(?:a[nñ]os?|meses?)\b", line, re.I))
            has_separator = any(sep in line for sep in (" - ", " – ", " — ", " | "))
            next_is_bullet = idx + 1 < len(exp_lines) and exp_lines[idx + 1].startswith(("•", "·", "▪", "▸", "-", "–", "—", "*"))
            is_short_heading = (4 <= len(line) <= 95 and not line.endswith(".") and len(line.split()) <= 12)
            if is_short_heading and (next_is_date or has_date_or_dur or (has_separator and not next_is_bullet) or (next_is_bullet and not date_indices)):
                add_exp_role(line)
            if len(experience_roles) >= 8:
                break

    # 3. Dynamic Headline roles from the top of the CV (lines below candidate name before first section)
    headline_roles = []
    ignored_top = ALL_CV_SECTION_HEADINGS | {"curriculum vitae", "curriculum", "cv", "hoja de vida"}
    for line in lines[1:8]:
        norm = fold_text(line).strip(": -")
        if norm in ALL_CV_SECTION_HEADINGS:
            break
        if re.search(r"@|https?://|linkedin\.com|\+?\d[\d\s().-]{7,}\d", line, re.I):
            continue
        # Skip social handles like "pedro-rolon97" or locations like "Central - Itauguá"
        if re.fullmatch(r"[a-z0-9._-]{4,35}", line.strip(), re.I) and ("-" in line or "_" in line or any(c.isdigit() for c in line)):
            continue
        if _looks_like_location(line):
            continue
        if line.endswith(".") or len(line) > 85 or len(line.split()) > 10:
            continue
        for fragment in re.split(r"\s*[|•·/]\s*", line):
            frag = _smart_title_case(fragment.strip(" -–—:"))
            if (
                3 <= len(frag) <= 65
                and fold_text(frag) not in ignored_top
                and not _looks_like_location(frag)
                and len(frag.split()) <= 7
            ):
                if fold_text(frag) not in {fold_text(r) for r in headline_roles}:
                    headline_roles.append(frag)
        if headline_roles:
            break

    roles = []
    for candidate in headline_roles[:2] + experience_roles[:6]:
        if fold_text(candidate) not in {fold_text(r) for r in roles}:
            roles.append(candidate)
    roles = roles[:8]

    sectors = _derive_dynamic_sectors_from_cv(roles, education, summary_anchors=summary_anchors, excluded_names=employer_lines)
    return {
        "roles": roles,
        "keywords": keywords,
        "sectors": sectors,
        "education": education,
        "skills": keywords,
        "experience_roles": experience_roles,
    }

_ollama_model_cache = {"model": None, "checked_at": 0.0}

def _ollama_models(timeout=2.5):
    """Return installed Ollama model names, or None when the service is unreachable."""
    base_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    try:
        response = requests.get(f"{base_url}/api/tags", timeout=timeout)
        response.raise_for_status()
        return [item.get("name", "") for item in response.json().get("models", [])]
    except Exception:
        return None

def _select_ollama_model(models):
    if not models:
        return None
    preferred = os.environ.get("OLLAMA_MODEL", "llama3.1:8b").strip()
    return (
        next((name for name in models if name == preferred), None)
        or next((name for name in models if name.startswith("llama")), None)
        or models[0]
    )

def local_ollama_model():
    """Return an installed local Ollama model, keeping a short TTL cache so busy inference never flips to offline."""
    now = time.monotonic()
    models = _ollama_models(timeout=2.5)
    selected = _select_ollama_model(models)
    if selected:
        _ollama_model_cache["model"] = selected
        _ollama_model_cache["checked_at"] = now
        return selected
    if _ollama_model_cache["model"] and (now - _ollama_model_cache["checked_at"]) < 300:
        return _ollama_model_cache["model"]
    return None

def ensure_local_ollama_service():
    """Start a managed Ollama service only for a BAT-launched session."""
    global _ollama_boot_attempted, _ollama_service_process
    if os.environ.get("JOBFINDER_MANAGE_OLLAMA") != "1":
        return None
    models = _ollama_models()
    if models is not None:
        return _select_ollama_model(models)
    if _ollama_boot_attempted or os.environ.get("OPENAI_API_KEY", "").strip():
        return None
    with _ollama_boot_lock:
        if _ollama_boot_attempted:
            return None
        _ollama_boot_attempted = True
        base_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
        if urlparse(base_url).hostname not in {"127.0.0.1", "localhost", "::1"}:
            return None
        executable = shutil.which("ollama")
        if not executable:
            local_app_data = Path(os.environ.get("LOCALAPPDATA", ""))
            candidates = [
                local_app_data / "Programs" / "Ollama" / "ollama.exe",
                Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Ollama" / "ollama.exe",
            ]
            executable = next((str(path) for path in candidates if path.is_file()), None)
        if not executable:
            app.logger.info("Ollama no está instalado; se mantiene disponible el modo sin IA.")
            return None
        try:
            # Keep it attached to the BAT console so closing that console also
            # ends Ollama, even if Python is forcibly closed with the window.
            _ollama_service_process = subprocess.Popen(
                [executable, "serve"], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            app.logger.exception("No se pudo iniciar automáticamente el servicio local de Ollama")
            return None
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            models = _ollama_models(timeout=0.6)
            if models is not None:
                model = _select_ollama_model(models)
                if model:
                    app.logger.info("Ollama quedó activo automáticamente con el modelo %s", model)
                else:
                    app.logger.info("Ollama inició; descargá el modelo configurado para habilitar IA.")
                return model
            time.sleep(0.4)
        app.logger.warning("Ollama está instalado, pero no respondió después del inicio automático.")
        return None

def stop_local_ollama_service():
    """Stop only the Ollama process started for this JobFinder session."""
    global _ollama_service_process
    process = _ollama_service_process
    _ollama_service_process = None
    if process is None or process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)
    else:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)

def enhance_cv_profile_with_ai(text, profile):
    """Use the configured model to derive CV-specific roles, related roles and skills."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    local_model = local_ollama_model() or ensure_local_ollama_service()
    if not local_model and not api_key:
        return profile, "No se encontró un modelo de IA. Inicia JobFinder con run_windows.bat con conexión a Internet para preparar Ollama y su modelo local."
    cv_text = split_cv_layout_columns(text)[:18000]
    # Omit obvious direct contact details before transmitting the CV text.
    cv_text = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[correo omitido]", cv_text)
    cv_text = re.sub(r"(?:\+?\d[\d\s().-]{7,}\d)", "[teléfono omitido]", cv_text)
    cv_text = re.sub(r"https?://(?:www\.)?linkedin\.com/\S+|linkedin\.com/\S+", "[perfil omitido]", cv_text, flags=re.I)
    schema = {
        "type": "object",
        "properties": {
            "roles": {"type": "array", "items": {"type": "string"}},
            "related_roles": {"type": "array", "items": {"type": "string"}},
            "keywords": {"type": "array", "items": {"type": "string"}},
            "sectors": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["roles", "related_roles", "keywords", "sectors"],
        "additionalProperties": False,
    }
    payload = {
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "store": False,
        "instructions": (
            "Actuás como reclutador y analista de CV. Extraé preferencias para vacantes en Paraguay, adaptadas a ESTE documento. "
            "Usá únicamente estudios, tareas, cargos y herramientas respaldados por el CV; no uses un catálogo fijo de profesiones. "
            "Devuelve 3 a 7 cargos objetivo basados en lo que la persona hizo y 3 a 6 cargos relacionados que podría realizar "
            "por sus funciones y habilidades transferibles. Las alternativas deben cambiar según el CV recibido, servir como "
            "sinónimos de búsqueda útiles y evitar saltos de profesión sin evidencia. No infieras seniority ni inventes sectores. "
            "Devuelve hasta 25 habilidades presentes en el documento y 1 a 4 sectores. "
            "Responde en español y solo con el objeto definido por el esquema."
        ),
        "input": [{"role": "user", "content": [{"type": "input_text", "text": cv_text}]}],
        "text": {"format": {"type": "json_schema", "name": "cv_search_profile", "strict": True, "schema": schema}},
        "max_output_tokens": 1000,
    }
    try:
        if local_model:
            base_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
            result = requests.post(f"{base_url}/api/chat", json={
                "model": local_model, "stream": False, "format": schema,
                "messages": [
                    {"role": "system", "content": payload["instructions"] + " Respondé únicamente con JSON válido."},
                    {"role": "user", "content": cv_text},
                ], "options": {"temperature": 0.1},
            }, timeout=(5, 75))
            result.raise_for_status()
            proposed = json.loads(result.json().get("message", {}).get("content", ""))
        else:
            response = requests.post("https://api.openai.com/v1/responses", json=payload,
                                     headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, timeout=45)
            response.raise_for_status()
            body = response.json()
            output_text = "".join(block.get("text", "") for item in body.get("output", [])
                                  if item.get("type") == "message" and item.get("role") == "assistant"
                                  for block in item.get("content", []) if block.get("type") == "output_text")
            proposed = json.loads(output_text)
        clean = lambda values, limit: list(dict.fromkeys(
            repair_cv_word_spacing(re.sub(r"\s+", " ", value)).strip(" ,.;")[:70]
            for value in values if isinstance(value, str) and value.strip()
        ))[:limit]
        roles = clean(proposed.get("roles", []), 7)
        related_roles = clean(proposed.get("related_roles", []), 6)
        keywords = clean(proposed.get("keywords", []), 25)
        sectors = clean(proposed.get("sectors", []), 4)
        if not roles or not keywords or not sectors:
            raise ValueError("El análisis no devolvió suficientes etiquetas.")
        # Keep locally extracted skills alongside model suggestions; never let the
        # remote model remove concrete evidence already found by the parser.
        profile = dict(profile)
        # Interleave grounded roles with CV-specific alternatives so both are
        # searchable immediately, including by the source-refresh queries.
        combined_roles = list(dict.fromkeys(roles[:2] + related_roles + roles[2:]))[:12]
        profile["roles"] = combined_roles
        profile["related_roles"] = related_roles
        profile["keywords"] = list(dict.fromkeys(keywords + profile.get("keywords", [])))[:40]
        profile["skills"] = profile["keywords"]
        profile["sectors"] = sectors
        source = f"Llama local ({local_model})" if local_model else "OpenAI"
        related_note = f" También propuso {len(related_roles)} cargos relacionados." if related_roles else ""
        return profile, f"{source} adaptó los cargos, habilidades y áreas a este CV.{related_note}"
    except Exception as exc:
        app.logger.info("No se pudo mejorar el perfil del CV con IA: %s", exc)
        return profile, "No se pudo completar el análisis con IA; usé el análisis local del CV."

def sync_cv_search_profile(con, user_id):
    cv = con.execute("SELECT extracted_text FROM user_cvs WHERE user_id=?", (user_id,)).fetchone()
    pref = con.execute("SELECT * FROM user_preferences WHERE user_id=?", (user_id,)).fetchone()
    if not pref:
        return pref
    if cv and cv["extracted_text"]:
        fingerprint = cv_text_fingerprint(cv["extracted_text"])
        if pref["cv_profile_hash"] != fingerprint:
            profile = build_cv_profile(cv["extracted_text"])
            con.execute("UPDATE user_preferences SET job_titles=?,keywords=?,sectors=?,cv_profile_hash=? WHERE user_id=?",
                        (", ".join(profile["roles"]), ", ".join(profile["keywords"]), ", ".join(profile["sectors"]), fingerprint, user_id))
            pref = con.execute("SELECT * FROM user_preferences WHERE user_id=?", (user_id,)).fetchone()
    repaired = [clean_profile_list(pref[field]) for field in ("job_titles", "keywords", "sectors")]
    if repaired != [pref[field] or "" for field in ("job_titles", "keywords", "sectors")]:
        con.execute("UPDATE user_preferences SET job_titles=?,keywords=?,sectors=? WHERE user_id=?",
                    (*repaired, user_id))
        pref = con.execute("SELECT * FROM user_preferences WHERE user_id=?", (user_id,)).fetchone()
    return pref

def analyze_cv_ats(text):
    content = split_cv_layout_columns(text or "")
    lower = content.casefold()
    lines = [line.strip() for line in split_cv_layout_columns(content).splitlines() if line.strip()]
    headings = {
        "Resumen": ("resumen", "resumen profesional", "perfil profesional", "acerca de mí", "acerca de mi", "sobre mí", "sobre mi", "about me", "summary", "professional profile", "objetivo profesional"),
        "Experiencia": ("experiencia", "experiencia laboral", "experiencia profesional", "work experience", "employment history"),
        "Educación": ("educación", "educacion", "educación y formación", "formación académica", "formacion academica", "education"),
        "Habilidades": ("habilidades", "habilidades técnicas", "habilidades blandas", "habilidades y competencias", "herramientas", "análisis comercial", "competencias", "conocimientos", "skills", "technical skills"),
        "Logros": ("logros", "logros destacados", "achievements", "resultados"),
    }
    all_headings = {fold_text(alias).strip(": -") for aliases in headings.values() for alias in aliases}
    def section_text(section_name):
        aliases = {fold_text(alias).strip(": -") for alias in headings[section_name]}
        start = None
        collected = []
        skill_aliases = {fold_text(alias).strip(": -") for alias in headings["Habilidades"]}
        if section_name == "Experiencia":
            sidebar = False
            for line in lines:
                normalized = fold_text(line).strip(": -")
                if start is None:
                    if normalized in aliases:
                        start = True
                    continue
                if normalized in skill_aliases:
                    sidebar = True
                    continue
                if sidebar:
                    has_period = bool(re.search(r"\b(?:19|20)\d{2}\b|\b\d+\s*(?:a[nñ]os?|meses?|years?|months?)\b", line, re.I))
                    looks_like_role = (
                        not line.lstrip().startswith(("•", "-", "*"))
                        and 4 <= len(line) <= 95
                        and (has_period or any(sep in line for sep in (" - ", " – ", " | ")))
                    )
                    if looks_like_role:
                        sidebar = False
                        collected.append(line)
                    continue
                if normalized in all_headings:
                    break
                collected.append(line)
            return "\n".join(collected).strip()
        for line in lines:
            normalized = fold_text(line).strip(": -")
            if section_name == "Habilidades" and normalized in skill_aliases:
                start = True
                continue
            if start is None:
                if normalized in aliases:
                    start = True
                continue
            if normalized in all_headings and not (section_name == "Habilidades" and normalized in skill_aliases):
                break
            collected.append(line)
        return "\n".join(collected).strip()

    raw_header_lines = [re.sub(r"\s+", " ", re.sub(r"(?<!\w)(?:[A-Za-zÁÉÍÓÚÜÑáéíóúüñ][ \t]){1,}[A-Za-zÁÉÍÓÚÜÑáéíóúüñ](?!\w)",
                                                        lambda m: re.sub(r"\s+", "", m.group(0)), line)).strip()
                        for line in (text or "").splitlines()[:9]]
    header_lines = [line for line in raw_header_lines if line]
    contact_lines = [line for line in header_lines if (
        re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|linkedin\.com", line, re.I)
        or (re.search(r"(?:\+?\d[\d\s().-]{7,}\d)", line)
            and not re.search(r"\b(?:19|20)\d{2}\b", line))
        or fold_text(line).strip().startswith(("ciudad ", "ubicacion ", "ubicación "))
    )]
    summary = section_text("Resumen")
    if not summary:
        # CVs diseñados suelen ubicar un párrafo de resumen bajo el encabezado sin título propio.
        # Detectar dinámicamente el primer párrafo narrativo antes de las secciones principales.
        summary_lines = []
        collecting = False
        for line in lines[1:24]:
            normalized = fold_text(line).strip(": -")
            if normalized in all_headings:
                break
            if re.search(r"@|linkedin\.com|https?://|\+?\d[\d .()-]{7,}", line, re.I):
                if collecting:
                    break
                continue
            if line.lstrip().startswith(("•", "-", "*")):
                if collecting:
                    break
                continue
            cleaned_line = re.sub(r"\s+", " ", line).strip()
            if not collecting:
                if len(cleaned_line) >= 55 and len(cleaned_line.split()) >= 9:
                    collecting = True
                    summary_lines.append(cleaned_line)
            else:
                if len(cleaned_line) < 15:
                    break
                summary_lines.append(cleaned_line)
                if len(" ".join(summary_lines)) >= 450:
                    break
        summary = " ".join(summary_lines).strip()
    experience = section_text("Experiencia")
    education = section_text("Educación")
    detected_skill_names = detect_cv_skills(content)
    skills = "\n".join("• " + skill for skill in detected_skill_names) or section_text("Habilidades")
    achievements = section_text("Logros")
    # ATS examples must be evidence from the currently analyzed file. If a
    # section is absent, say so instead of filling it with another profile's
    # profession, tools, dates, education or fabricated metrics.
    def evidence_excerpt(value, max_lines=5, max_chars=900):
        selected = [line.strip() for line in (value or "").splitlines() if line.strip()]
        return "\n".join(selected[:max_lines])[:max_chars]
    cv_profile = build_cv_profile(content)
    role_evidence = evidence_excerpt("\n".join(cv_profile.get("experience_roles", []) or cv_profile.get("roles", [])), 3)
    summary_example = evidence_excerpt(summary) or "No se encontró un resumen en este CV; no se propone texto con datos supuestos."
    experience_example = evidence_excerpt(experience) or "No se detectó experiencia en este archivo; agregá únicamente cargos, empresas, tareas y fechas reales."
    education_example = evidence_excerpt(education) or "No se detectó formación en este archivo; no se completan carrera, institución ni fechas por suposición."
    skills_example = evidence_excerpt(skills, 12) or "No se detectaron habilidades separadas en este archivo."
    quantified_evidence = evidence_excerpt(achievements) or evidence_excerpt("\n".join(
        line for line in (experience or "").splitlines()
        if re.search(r"\d", line) and re.search(r"\b(?:%|clientes|proyectos|registros|ventas|personas|horas|d[ií]as|meses|a[nñ]os)\b", line, re.I)
    ), 4)
    achievements_example = quantified_evidence or "No se encontró un logro cuantificado en este CV. Añadí solo un resultado real que puedas explicar; no inventes cifras."
    contact_example = evidence_excerpt("\n".join(contact_lines), 5) or "No se detectaron datos de contacto legibles en este archivo."
    dated_experience_example = evidence_excerpt("\n".join(
        line for line in (experience or "").splitlines() if re.search(r"(?:19|20)\d{2}|actualidad|presente", line, re.I)
    ), 3) or "No se detectaron fechas laborales en este CV; no se propone una cronología inventada."
    measurable_source = "\n".join(part for part in (achievements, experience, summary) if part)
    measurable = bool(re.search(
        r"\b\d+(?:[.,]\d+)?\s*(?:%|por ciento|horas?|d[ií]as?|clientes?|proyectos?|personas?|registros?|ventas?|sucursales?|usuarios?|equipos?|campa[nñ]as?|cubiertos?|unidades?|millones?|mil)\b",
        measurable_source, re.I))
    action_verbs_found = bool(re.search(
        r"\b(?:gesti[oó]n|an[aá]lisis|implementaci[oó]n|automatizaci[oó]n|desarrollo|coordinaci[oó]n|elaboraci[oó]n|control|seguimiento|optimizaci[oó]n|evaluaci[oó]n|dise[nñ]o|planificaci[oó]n|"
        r"lider[eé]|reduj[eo]|aument[oó]|increment[oó]|ahorr[oó]|mejor[oó]|gener[eé]|automatiz[eé]|implement[eé]|cre[eé]|dirig[ií]|ejecut[eé]|gestion[eé]|optimic[eé]|desarroll[eé]|"
        r"led|managed|built|reduced|increased|saved|improved|designed|developed|automated)\b",
        measurable_source, re.I))
    summary_heading_present = any(
        fold_text(line).strip(": -") in CV_SECTION_HEADINGS["summary"]
        for line in lines
    )
    # Inspect original pypdf layout for a true multi-column sidebar (>= 6 lines sharing the same
    # vertical column gutter x-position, ignoring right-aligned dates and horizontal skill lists).
    gutter_positions = []
    for line in (text or "").splitlines():
        if re.search(rf"\s{{8,}}(?:{_MONTH_PATTERN}\s+)?(?:19|20)\d{{2}}", line, re.I):
            continue
        matches = list(re.finditer(r"\s{8,}", line))
        # A true 2-column sidebar splits a line into 2 columns with 1 main gutter (not a 5-item skill row).
        if len(matches) == 1 and line[:matches[0].start()].strip() and line[matches[0].end():].strip():
            # Bucket x-position in bins of 4 chars to detect vertical alignment
            gutter_positions.append(matches[0].end() // 4)
    max_aligned_gutter = Counter(gutter_positions).most_common(1)[0][1] if gutter_positions else 0
    ats_single_column = max_aligned_gutter < 6
    has_date_ranges = bool(re.search(r"\b(?:19|20)\d{2}\b.{0,32}(?:19|20)\d{2}\b|\b(?:19|20)\d{2}\s*[-–]\s*(?:actual|presente|present|(?:19|20)\d{2})", content, re.I))
    has_employment_duration = bool(re.search(r"\b\d+\s*(?:a[nñ]os?|meses?)\b", experience, re.I))
    readable_employment_period = has_date_ranges or has_employment_duration
    normalized_education = re.sub(r"\s+", " ", fold_text(education))
    edu_lines = [l.strip() for l in (education or "").splitlines() if l.strip()]
    has_education_title = bool(edu_lines and any(len(l.split()) >= 2 for l in edu_lines))
    has_education_institution = bool(
        len(edu_lines) >= 2
        or any(sep in education for sep in (" - ", " – ", " | ", ", "))
        or re.search(r"\b(?:universidad|instituto|colegio|facultad|escuela|academia|centro|snpp|sinafocal|college|school|university)\b", normalized_education)
    )
    has_education_status = bool(re.search(r"(?:19|20)\d{2}|en curso|cursando|actual|finalizad[oa]|egresad[oa]|completad[oa]", normalized_education))
    current_study = re.search(r"\b(?:en curso|cursando)\b", normalized_education)
    estimated_completion = bool(current_study and re.search(r"\b(?:19|20)\d{2}\b", normalized_education[current_study.end():current_study.end() + 50]))
    education_complete = bool(education and has_education_title and has_education_institution and has_education_status
                              and (not current_study or estimated_completion))
    if education and has_education_title and has_education_institution and current_study and not estimated_completion:
        education_action = "La carrera y la institución sí aparecen en este CV. Como figura “Cursando”, agregá el año estimado de finalización para completar ese dato."
    elif education and has_education_title and has_education_institution:
        education_action = "La carrera, la institución y el estado o año de finalización aparecen en el CV."
    else:
        education_action = "Incluí carrera o título, institución y año/estado. Si todavía cursás, indicá “En curso” y la fecha estimada."
    sections = [
        {"name": "Contacto", "current": "\n".join(contact_lines) or "No se detectaron datos de contacto claramente legibles.",
         "action": "Colocá nombre, ciudad, teléfono y correo como texto normal en el encabezado. Agregá LinkedIn o portafolio si son relevantes.",
         "example": contact_example},
        {"name": "Resumen profesional", "current": summary or "No se detectó una sección de resumen profesional.",
         "action": "Escribí 2 o 3 líneas que indiquen tu especialidad, experiencia, herramientas principales y el tipo de aporte que ofrecés.",
         "example": summary_example},
        {"name": "Experiencia", "current": experience or "No se detectó una sección de experiencia con un título estándar.",
         "action": "Para cada empleo, indicá cargo, empresa y fechas. Convertí tareas generales en logros concretos; empezá cada viñeta con un verbo de acción.",
         "example": experience_example},
        {"name": "Educación", "current": education or "No se detectó una sección de educación con un título estándar.",
         "action": "Incluí título o carrera, institución, ciudad y fecha de finalización. Si todavía cursás, indicá “En curso” y la fecha estimada.",
         "example": education_example},
        {"name": "Habilidades", "current": skills or "No se detectó una sección separada de habilidades.",
         "action": "Añadí una sección simple con herramientas y conocimientos que también aparezcan en la descripción del puesto. Evitá barras gráficas o niveles visuales.",
         "example": skills_example},
        {"name": "Logros medibles", "current": achievements or ("Se encontraron números en el CV, pero no una sección de logros." if measurable else "No se detectaron resultados cuantificados."),
         "action": "Donde sea posible, agregá cantidades, porcentajes, plazos o alcance. No inventes cifras: usá solo resultados que puedas explicar.",
         "example": achievements_example},
    ]
    checks = [
        {"name": "Datos de contacto", "passed": bool(re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", content)) and bool(re.search(r"(?:\+?\d[\d\s().-]{7,}\d)", content)), "points": 15,
         "action": sections[0]["action"], "example": sections[0]["example"]},
        {"name": "Cargo objetivo", "passed": bool(suggest_cv_search_profile(content)[0]), "points": 10,
         "action": "Escribí el cargo exacto que te interesa y colocá primero las palabras clave que aparecen en ese aviso.",
         "example": role_evidence or "No se identificó un cargo en este CV; elegí un objetivo basado en la experiencia que realmente figura en el documento."},
        {"name": "Experiencia", "passed": bool(experience), "points": 15, "action": sections[2]["action"], "example": sections[2]["example"]},
        {"name": "Educación", "passed": bool(education), "points": 10, "action": sections[3]["action"], "example": sections[3]["example"]},
        {"name": "Habilidades", "passed": bool(skills), "points": 10, "action": sections[4]["action"], "example": sections[4]["example"]},
        {"name": "Extensión legible", "passed": 250 <= len(content.split()) <= 1100, "points": 15,
         "action": "Revisá que el CV tenga suficiente detalle sin repetir información. Para muchos perfiles, una o dos páginas son fáciles de leer.",
         "example": f"El texto extraído tiene {len(content.split())} palabras. Como referencia, apuntá a unas 250–1.100 palabras y priorizá lo relevante para el puesto."},
        {"name": "Logros medibles", "passed": measurable, "points": 10, "action": sections[5]["action"], "example": sections[5]["example"]},
        {"name": "Secciones identificables", "passed": sum(bool(section_text(name)) for name in headings) >= 2, "points": 10,
         "action": "Usá encabezados convencionales como Resumen profesional, Experiencia, Educación y Habilidades. Mantené una columna y texto seleccionable.",
         "example": "Encabezados reconocidos en este CV: " + (", ".join(name for name in headings if section_text(name)) or "ninguno claramente identificable." )},
        {"name": "Diseño compatible con ATS", "passed": ats_single_column, "points": 10,
         "action": "El texto extraído muestra varias líneas en columnas o bloques laterales. Para postulaciones por ATS, prepará una versión de una sola columna sin tablas.",
         "example": "Nombre y contacto\nResumen profesional\nExperiencia\nEducación\nHabilidades"},
        {"name": "Resumen con encabezado", "passed": bool(summary and summary_heading_present), "points": 5,
         "action": "El resumen aparece sin un título reconocible. Agregá un encabezado claro, por ejemplo “Resumen profesional” o “Perfil profesional”, antes del párrafo.",
         "example": ("Resumen detectado en este CV:\n" + evidence_excerpt(summary) if summary else summary_example)},
        {"name": "Verbos de acción y funciones claras", "passed": action_verbs_found, "points": 10,
         "action": "Describí tus responsabilidades y aportes comenzando cada viñeta con verbos de acción claros (ej.: gestioné, implementé, diseñé, coordiné, automatizé).",
         "example": experience_example},
        {"name": "Fechas laborales legibles", "passed": readable_employment_period, "points": 5,
         "action": ("El CV ya declara duraciones por empleo; para que un reclutador pueda verificar la cronología, agregá mes/año de inicio y fin o ‘Actualidad’." if has_employment_duration and not has_date_ranges else "Usá fechas consistentes para cada empleo, con mes y año de inicio y fin o ‘Actualidad’. Así se entiende la duración y continuidad laboral."),
         "example": dated_experience_example},
        {"name": "Educación verificable", "passed": education_complete, "points": 5,
         "action": education_action,
         "example": education_example},
    ]
    possible_points = sum(check["points"] for check in checks)
    score = min(100, round(100 * sum(check["points"] for check in checks if check["passed"]) / possible_points))
    return {"score": score, "checks": checks, "sections": sections,
            "source_grounded": True, "source_text": content}

def reported_listing_age_days(text, strict=False):
    """Extract explicit relative posting age in days; never mistake expiry countdowns or generic 'hoy' for a posting date."""
    value = fold_text(text or "")
    if not value:
        return None
    number_words = {
        "un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4,
        "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
        "once": 11, "doce": 12,
        "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
        "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
        "eleven": 11, "twelve": 12,
    }
    ages = []
    patterns = (
        r"\bhace\s+(?:mas\s+de\s+)?(\+?\d+|un|una|uno|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez|once|doce)\+?\s*(minutos?|horas?|dias?|semanas?|mes(?:es)?|anos?)\b",
        r"\b(?:more\s+than\s+|over\s+)?(\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)\+?\s*(minutes?|hours?|days?|weeks?|months?|years?)\s+ago\b",
    )
    for pattern in patterns:
        for match in re.finditer(pattern, value):
            raw_number, unit = match.groups()
            plus_bump = 1 if ("mas de" in match.group(0) or "more than" in match.group(0) or "over" in match.group(0) or "+" in match.group(0)) else 0
            clean_num = raw_number.lstrip("+")
            count = int(clean_num) if clean_num.isdigit() else number_words.get(clean_num, 0)
            if unit.startswith(("minuto", "minute", "hora", "hour")):
                ages.append(0)
            elif unit.startswith(("ano", "year")):
                ages.append(count * 365 + plus_bump)
            elif unit.startswith(("mes", "month")):
                ages.append(count * 30 + plus_bump)
            elif unit.startswith(("semana", "week")):
                ages.append(count * 7 + plus_bump)
            else:
                ages.append(count + plus_bump)
    if re.search(r"(?:\+\s*30\s*dias?|30\+\s*days?|mas\s+de\s+(?:30\s*dias|un\s+mes)|more\s+than\s+(?:30\s*days|a\s+month))", value):
        ages.append(31)
    if re.search(r"\b(?:publicad[oa]|actualizad[oa]|posted|published)\s+(?:el\s+)?(?:ayer|yesterday)\b", value):
        ages.append(1)
    if re.search(r"\b(?:publicad[oa]|actualizad[oa]|posted|published)\s+(?:el\s+)?(?:hoy|today)\b|\bhace\s+(?:unas?\s+horas?|unos?\s+minutos?|poco|menos\s+de\s+un\s+dia)\b|\bjust\s+posted\b", value):
        ages.append(0)
    if not strict and not ages:
        if re.search(r"\b(ayer|yesterday)\b", value):
            ages.append(1)
    if not ages:
        return None
    # If any explicit posting age in the text indicates an old listing, prefer the oldest
    # so generic freshness words elsewhere on the page cannot mask a 9-month-old post.
    return max(ages)

SPANISH_MONTHS = {
    "enero": 1, "ene": 1, "febrero": 2, "feb": 2, "marzo": 3, "mar": 3,
    "abril": 4, "abr": 4, "mayo": 5, "may": 5, "junio": 6, "jun": 6,
    "julio": 7, "jul": 7, "agosto": 8, "ago": 8, "septiembre": 9, "setiembre": 9, "sep": 9, "set": 9,
    "octubre": 10, "oct": 10, "noviembre": 11, "nov": 11, "diciembre": 12, "dic": 12,
    "january": 1, "jan": 1, "february": 2, "march": 3, "april": 4, "apr": 4,
    "june": 6, "july": 7, "august": 8, "aug": 8, "september": 9,
    "october": 10, "november": 11, "december": 12, "dec": 12,
}

def parse_public_date(value):
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(raw).date()
    except (TypeError, ValueError, OverflowError):
        pass
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).date()
        except ValueError:
            continue
    folded = fold_text(raw)
    m_es = re.search(r"\b(\d{1,2})\s+(?:de\s+)?([a-z]{3,10})\s+(?:de\s+|del\s+)?(20\d{2})\b", folded)
    if m_es and m_es.group(2) in SPANISH_MONTHS:
        try:
            return date(int(m_es.group(3)), SPANISH_MONTHS[m_es.group(2)], int(m_es.group(1)))
        except ValueError:
            pass
    m_en = re.search(r"\b([a-z]{3,10})\s+(\d{1,2}),?\s+(20\d{2})\b", folded)
    if m_en and m_en.group(1) in SPANISH_MONTHS:
        try:
            return date(int(m_en.group(3)), SPANISH_MONTHS[m_en.group(1)], int(m_en.group(2)))
        except ValueError:
            pass
    return None

def extract_listing_dates(soup, context=""):
    published = None
    expires = None
    for meta in soup.find_all("meta"):
        key = " ".join(str(meta.get(attr, "")) for attr in ("property", "name", "itemprop")).casefold()
        value = meta.get("content")
        if any(term in key for term in ("datepublished", "dateposted", "published_time", "publishdate", "article:published")):
            published = published or parse_public_date(value)
        if any(term in key for term in ("validthrough", "expirationdate", "dateexpires", "expirydate")):
            expires = expires or parse_public_date(value)

    def inspect_json(value):
        nonlocal published, expires
        if isinstance(value, dict):
            for key, item in value.items():
                key_l = str(key).casefold()
                if key_l in ("datepublished", "dateposted"):
                    published = published or parse_public_date(item)
                elif key_l in ("validthrough", "expirationdate", "dateexpires"):
                    expires = expires or parse_public_date(item)
                else:
                    inspect_json(item)
        elif isinstance(value, list):
            for item in value:
                inspect_json(item)

    for script in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        try:
            inspect_json(json.loads(script.string or script.get_text()))
        except (ValueError, TypeError):
            continue
    for time_tag in soup.find_all("time"):
        key = str(time_tag.get("itemprop", "")).casefold()
        if key in ("datepublished", "dateposted"):
            published = published or parse_public_date(time_tag.get("datetime") or time_tag.get_text(" ", strip=True))
        elif key in ("validthrough", "expirationdate"):
            expires = expires or parse_public_date(time_tag.get("datetime") or time_tag.get_text(" ", strip=True))

    main_node = soup.find("main") or soup.find("article") or soup.body or soup
    full_text = main_node.get_text(" ", strip=True) if hasattr(main_node, "get_text") else soup.get_text(" ", strip=True)
    # Strip "similar jobs" sections so dates from unrelated recommendations don't pollute this listing.
    full_text = re.split(r"(?:empleos\s+similares|ofertas\s+similares|vacantes\s+similares|similar\s+jobs|otros\s+empleos)", full_text, maxsplit=1, flags=re.I)[0]
    age = reported_listing_age_days(context, strict=True)
    if age is None:
        age = reported_listing_age_days(full_text, strict=True)
    if published is None and age is not None:
        published = date.today() - timedelta(days=age)

    if published is None:
        # Plain dates count only when the surrounding text identifies them as publication dates.
        for text in (context, full_text):
            match = re.search(
                r"(?:publicad[oa]|publicaci[oó]n|published|posted|fecha de publicaci[oó]n)[^\d]{0,30}"
                r"(\d{1,2}[/-]\d{1,2}[/-]20\d{2}|20\d{2}-\d{2}-\d{2}|\d{1,2}\s+(?:de\s+)?[a-zA-Z]{3,10}\s+(?:de\s+|del\s+)?20\d{2})",
                text, re.I)
            if match:
                published = parse_public_date(match.group(1))
                if published:
                    break
    if expires is None:
        for text in (context, full_text):
            match = re.search(
                r"(?:hasta|vence|vencimiento|fecha l[ií]mite|deadline|apply before)[^\d]{0,30}"
                r"(\d{1,2}[/-]\d{1,2}[/-]20\d{2}|20\d{2}-\d{2}-\d{2}|\d{1,2}\s+(?:de\s+)?[a-zA-Z]{3,10}\s+(?:de\s+|del\s+)?20\d{2})",
                text, re.I)
            if match:
                expires = parse_public_date(match.group(1))
                if expires:
                    break
    return published, expires

LISTING_CLOSED_MARKERS = (
    "esta vacante ya no esta disponible", "esta oferta ya no esta disponible",
    "la oferta se encuentra finalizada", "la oferta se encuentra finalizado",
    "esta oferta se encuentra finalizada", "esta vacante se encuentra finalizada",
    "oferta finalizada", "vacante finalizada", "proceso de seleccion finalizado",
    "el proceso ha finalizado", "convocatoria finalizada",
    "la vacante ha sido cerrada", "postulacion cerrada", "ya no se aceptan postulaciones",
    "this job is no longer available", "this job is closed", "position has been filled",
    "no longer accepting applications", "job posting has expired",
)

def fetch_active_listing_page(url, headers):
    response = requests.get(url, headers=headers, timeout=(3, 5), allow_redirects=True)
    if response.status_code in (404, 410):
        return {"closed": True}
    response.raise_for_status()
    response.encoding = response.apparent_encoding or response.encoding or "utf-8"
    soup = BeautifulSoup(repair_mojibake(response.text), "html.parser")
    page_text = fold_text(repair_mojibake(soup.get_text(" ", strip=True)))
    if any(marker in page_text for marker in LISTING_CLOSED_MARKERS):
        return {"closed": True}
    return soup

def validate_listing_page(url, headers, context=""):
    soup = fetch_active_listing_page(url, headers)
    if isinstance(soup, dict) and soup.get("closed"):
        return {"closed": True, "published_date": None, "expiry_date": None}
    if soup is None:
        return None
    published, expires = extract_listing_dates(soup, context)
    if expires and expires < date.today():
        return None
    return {"published_date": published.isoformat() if published else None,
            "expiry_date": expires.isoformat() if expires else None}

def is_aggregate_listing(title, url):
    """Classify a category/search landing page that intentionally contains many jobs."""
    parsed = urlparse(url or "")
    host, path, query = parsed.netloc.lower(), parsed.path.lower(), parsed.query.lower()
    title_l = fold_text(title)
    if (re.match(r"^\s*(?:\d+\+?\s+)?empleos?\s+de\b", title_l) or
        re.match(r"^\s*\d+\s+(?:mas\s+)?(?:ofertas|vacantes|empleos?)\b", title_l) or
        re.match(r"^\s*\d+\s+mas\s+(?:empleos?|ofertas|vacantes)\b", title_l) or
        re.search(r"\b(?:empleos?|vacantes?)\s+(?:de|para)\s+.+\b\d+\s+ofertas?\s+de\s+empleo\b", title_l) or
        re.search(r"\bofertas?\s+de\s+empleo\b.*\b\d+\s*$", title_l)):
        return True
    if "computrabajo" in host and path.startswith("/trabajo-de-"):
        return True
    if "buscojobs" in host and re.search(r"/ofertas/ts\d+", path):
        return True
    if "linkedin.com" in host and "/jobs/" in path and "/jobs/view/" not in path:
        return True
    if any(token in path for token in ("/search", "/job-search", "/empleos/busqueda")):
        return True
    if any(key in query for key in ("q=", "query=", "keywords=", "search=")) and not re.search(r"(?:id|jk)=", query):
        return True
    return False


def _geo_reference_data():
    """Build country, subdivision and city references from maintained datasets."""
    country_names = []
    paraguay_subdivisions = set()
    if pycountry:
        for country in pycountry.countries:
            for attr in ("name", "official_name", "common_name"):
                name = getattr(country, attr, "")
                folded = fold_text(name)
                if len(folded) > 2:
                    country_names.append((folded, country.alpha_2))
        paraguay_subdivisions = {
            fold_text(item.name) for item in pycountry.subdivisions
            if item.country_code == "PY"
        }
    cities = {}
    if geonamescache:
        for item in geonamescache.GeonamesCache().get_cities().values():
            name = fold_text(item.get("name", ""))
            code = item.get("countrycode")
            if len(name) > 2 and code:
                cities.setdefault(name, set()).add(code)
    return country_names, paraguay_subdivisions, cities


GEO_COUNTRY_NAMES, PARAGUAY_SUBDIVISIONS, GEO_CITY_COUNTRIES = _geo_reference_data()

def _matching_geo_names(value, names):
    tokens = re.findall(r"[a-z0-9]+", fold_text(value or ""))
    found = set()
    for start in range(len(tokens)):
        for end in range(start + 1, min(len(tokens), start + 6) + 1):
            phrase = " ".join(tokens[start:end])
            if phrase in names:
                found.add(phrase)
    return found

def is_paraguay_vacancy(title="", url="", context="", location=""):
    """Return true only when a vacancy/page is explicitly tied to Paraguay."""
    parsed = urlparse(url or "")
    host = parsed.netloc.lower().split(":")[0]
    location_text = "" if fold_text(location).strip() == "paraguay (confirmar ubicacion)" else location
    place_evidence = " ".join((title or "", location_text or ""))
    country_evidence = " ".join((place_evidence, context or ""))
    def countries_mentioned(value):
        matched = set()
        folded = fold_text(value)
        for country_name, code in GEO_COUNTRY_NAMES:
            if re.search(rf"(?<![a-z]){re.escape(country_name)}(?![a-z])", folded):
                matched.add(code)
        return matched
    country_codes = countries_mentioned(place_evidence)
    matched_places = _matching_geo_names(place_evidence, GEO_CITY_COUNTRIES)
    place_country_codes = {code for place in matched_places for code in GEO_CITY_COUNTRIES[place]}
    place_country_codes.update(country_codes)
    if place_country_codes:
        # A foreign city in the posting title must not pass just because the source
        # search itself was limited to Paraguay.
        return place_country_codes == {"PY"}
    context_country_codes = countries_mentioned(context or "")
    if context_country_codes and "PY" not in context_country_codes:
        return False
    if context_country_codes == {"PY"}:
        return True
    if _matching_geo_names(place_evidence, PARAGUAY_SUBDIVISIONS):
        return True
    if "paraguay" in fold_text(country_evidence):
        return True
    # Localized Paraguayan domains are evidence only when the content has no foreign location.
    return host.endswith((".com.py", ".org.py", ".gov.py"))

NON_VACANCY_PATH_MARKERS = (
    "/contacto", "/contact", "/catalogo/", "/empresas", "/nosotros", "/about",
    "/login", "/registro", "/register", "/blog/", "/job-descriptions/",
    "/privacy", "/privacidad", "/terms", "/terminos", "/ayuda", "/faq",
    "/productos/", "/servicios/", "/sucursales", "/institucional",
    "/avisosempleos", "/comercio-exterior",
)
NON_VACANCY_TITLES = {
    "contacto", "ver empleos", "empleadores y reclutadores", "iniciar sesion",
    "registrarse", "registrate", "electrodomesticos", "comercio exterior",
    "acerca de", "nosotros", "empresas", "inicio", "buscar empleos",
    "publica tu vacancia", "politica de privacidad", "terminos y condiciones",
}

def is_individual_vacancy(title, url):
    """Reject job-search/category pages and non-vacancy site pages so every card opens one concrete vacancy."""
    parsed = urlparse(url or "")
    host, path, query = parsed.netloc.lower(), parsed.path.lower(), parsed.query.lower()
    title_l = fold_text(title).strip()
    if not parsed.scheme.startswith("http") or not parsed.netloc:
        return False
    if not title_l or len(title_l) < 4 or title_l in NON_VACANCY_TITLES:
        return False
    if "job description" in title_l or "duties, skills & salary" in title_l:
        return False
    if is_aggregate_listing(title, url):
        return False
    clean_path = path.rstrip("/")
    if any(marker in path for marker in NON_VACANCY_PATH_MARKERS):
        if not re.search(r"(?:id|job|vacancy|oferta|vacante|empleo)[-_=/]?\d{3,}", path + "?" + query):
            return False
    if "computrabajo" in host and clean_path.endswith("/empleos"):
        return False
    if "buscojobs" in host and re.search(r"/ofertas/ts\d+", path):
        return False
    if "linkedin.com" in host and "/jobs/view/" not in path:
        return False
    if "indeed." in host and "/viewjob" in path and not re.search(r"(?:^|&)jk=", query):
        return False
    if any(term in path for term in ("/search", "/job-search", "/empleos/", "/vacantes/")):
        if not re.search(r"(?:id|job|vacancy|oferta)[-_=/]?\d{4,}", path):
            return False
    if any(key in query for key in ("q=", "query=", "keywords=", "search=")):
        if not re.search(r"(?:id|jk)=", query):
            return False
    return True

@app.route("/my-cv", methods=["GET", "POST"])
@login_required
def my_cv():
    if request.method == "POST":
        wants_json = (
            request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in request.headers.get("Accept", "")
        )
        def fail_upload(message, status=400):
            if wants_json:
                return jsonify({"ok": False, "error": message}), status
            flash(message)
            return redirect(url_for("my_cv"))

        upload = request.files.get("cv_file")
        if not upload or not upload.filename:
            return fail_upload("Seleccioná un CV (PDF, DOCX o TXT) para cargar.")
        original = secure_filename(upload.filename)
        ext = Path(original).suffix.lower()
        if ext not in CV_ALLOWED_EXTENSIONS:
            return fail_upload("Formato no admitido. Subí un archivo PDF, DOCX o TXT.")
        stored = f"{session['user_id']}_{uuid.uuid4().hex}{ext}"
        destination = PRIVATE_UPLOAD_DIR / stored
        upload.save(destination)
        try:
            extracted = extract_cv_text(destination, ext)
            if len(extracted.strip()) < 30:
                raise ValueError("No se pudo extraer suficiente texto. Si tu PDF es escaneado como imagen, necesitás un PDF con texto seleccionable.")
            skills = detect_cv_skills(extracted)
            profile = build_cv_profile(extracted, skills)
            profile, ai_notice = enhance_cv_profile_with_ai(extracted, profile)
            ats_report = analyze_cv_ats(extracted)
            with db() as con:
                previous = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?", (session["user_id"],)).fetchone()
                con.execute("""INSERT INTO user_cvs(user_id,original_name,stored_name,extracted_text,skills,uploaded_at)
                    VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT(user_id) DO UPDATE SET original_name=excluded.original_name,
                    stored_name=excluded.stored_name, extracted_text=excluded.extracted_text,
                    skills=excluded.skills, uploaded_at=CURRENT_TIMESTAMP""",
                    (session["user_id"], original, stored, extracted, ", ".join(profile.get("skills") or skills)))
                con.execute("""INSERT INTO user_preferences(user_id,job_titles,keywords,sectors,location,modality,remote_allowed,cv_profile_hash)
                    VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        job_titles=excluded.job_titles,
                        keywords=excluded.keywords,
                        sectors=excluded.sectors,
                        cv_profile_hash=excluded.cv_profile_hash""",
                    (session["user_id"], ", ".join(profile["roles"]), ", ".join(profile["keywords"]),
                     ", ".join(profile["sectors"]), "Paraguay", "", 0, cv_text_fingerprint(extracted)))
                cur = con.execute("INSERT INTO cv_ats_history(user_id,original_name,score,report_json) VALUES(?,?,?,?)",
                                  (session["user_id"], original, ats_report["score"], json.dumps(ats_report, ensure_ascii=False)))
                scan_id = cur.lastrowid
            if previous:
                old = PRIVATE_UPLOAD_DIR / previous["stored_name"]
                if old.exists() and old.name != stored:
                    old.unlink()
            _clear_user_ai_rank_cache(session["user_id"])
            start_background_refresh(session["user_id"])
            flash(f"CV analizado y test ATS completado ({ats_report['score']}/100). Tus preferencias se actualizaron automáticamente.")
            if ai_notice:
                flash(ai_notice)
            redirect_target = url_for("my_cv", scan=scan_id)
            if wants_json:
                return jsonify({
                    "ok": True,
                    "scan_id": scan_id,
                    "score": ats_report["score"],
                    "roles_count": len(profile.get("roles") or []),
                    "skills_count": len(profile.get("keywords") or []),
                    "passed_count": sum(1 for c in ats_report["checks"] if c["passed"]),
                    "total_checks": len(ats_report["checks"]),
                    "redirect_url": redirect_target,
                    "preferences_url": url_for("preferences"),
                    "dashboard_url": url_for("dashboard"),
                })
            return redirect(redirect_target)
        except Exception as exc:
            if destination.exists():
                destination.unlink()
            return fail_upload(f"No se pudo analizar el CV: {exc}", status=422)
    with db() as con:
        cv = con.execute("SELECT original_name,stored_name,skills,uploaded_at,extracted_text FROM user_cvs WHERE user_id=?", (session["user_id"],)).fetchone()
        cv_profile = build_cv_profile(cv["extracted_text"]) if cv else None
        cv_display_text = split_cv_layout_columns(cv["extracted_text"]) if cv else ""
        history = con.execute("SELECT id,original_name,score,scanned_at FROM cv_ats_history WHERE user_id=? ORDER BY id DESC LIMIT 20", (session["user_id"],)).fetchall()
        selected = con.execute("SELECT report_json,original_name,scanned_at FROM cv_ats_history WHERE user_id=? AND id=?", (session["user_id"], request.args.get("scan", type=int))).fetchone() if request.args.get("scan", type=int) else None
        ats_text = cv["extracted_text"] if cv else ""
        if cv and request.args.get("ats") == "1":
            cv_path = PRIVATE_UPLOAD_DIR / cv["stored_name"]
            if cv_path.exists():
                ats_text = extract_cv_text(cv_path, cv_path.suffix.lower())
        ats_report = json.loads(selected["report_json"]) if selected else (analyze_cv_ats(ats_text) if cv and request.args.get("ats") == "1" else None)
        ats_source_name = selected["original_name"] if selected else (cv["original_name"] if cv and ats_report else None)
        ats_source_text = ats_report.get("source_text") if ats_report and ats_report.get("source_grounded") else None
        if selected and ats_report and not ats_report.get("source_grounded"):
            # Older reports stored generic sample text and did not retain the
            # analyzed file's extracted text. Never present those samples as CV evidence.
            legacy_note = "Este escaneo anterior no conserva el texto del archivo para verificar esta recomendación. Volvé a cargar ese CV y ejecutá un test nuevo para obtener ejemplos fieles."
            for item in ats_report.get("checks", []):
                item["example"] = legacy_note
            for item in ats_report.get("sections", []):
                item["example"] = legacy_note
            ats_source_text = None
    ollama_model = local_ollama_model()
    return render_template("my_cv.html", cv=cv, cv_profile=cv_profile, cv_display_text=cv_display_text, ats_report=ats_report, history=history,
                           ats_source_name=ats_source_name, ats_source_text=ats_source_text,
                           ai_configured=bool(os.environ.get("OPENAI_API_KEY", "").strip() or ollama_model),
                           ai_provider="Llama local" if ollama_model else "OpenAI")

@app.route("/my-cv/ats", methods=["POST"])
@login_required
def run_cv_ats():
    with db() as con:
        cv = con.execute("SELECT original_name,stored_name,extracted_text FROM user_cvs WHERE user_id=?", (session["user_id"],)).fetchone()
    if not cv:
        flash("Primero subí y analizá tu currículum.")
        return redirect(url_for("my_cv"))
    try:
        path = PRIVATE_UPLOAD_DIR / cv["stored_name"]
        extracted = extract_cv_text(path, path.suffix.lower()) if path.exists() else cv["extracted_text"]
        if len((extracted or "").strip()) < 30:
            raise ValueError("No se pudo leer suficiente texto del CV. Cargá un PDF con texto seleccionable o un archivo DOCX/TXT.")
        report = analyze_cv_ats(extracted)
        with db() as con:
            con.execute("UPDATE user_cvs SET extracted_text=?,skills=? WHERE user_id=?", (extracted, ", ".join(detect_cv_skills(extracted)), session["user_id"]))
            cur = con.execute("INSERT INTO cv_ats_history(user_id,original_name,score,report_json) VALUES(?,?,?,?)",
                              (session["user_id"], cv["original_name"], report["score"], json.dumps(report, ensure_ascii=False)))
            scan_id = cur.lastrowid
        flash("Test ATS completado y guardado en el historial.")
        return redirect(url_for("my_cv", scan=scan_id) + "#atsResult")
    except Exception as exc:
        flash(f"No se pudo completar el test ATS: {exc}")
        return redirect(url_for("my_cv"))

@app.route("/my-cv/ats-history/delete", methods=["POST"])
@login_required
def delete_cv_ats_history():
    with db() as con:
        con.execute("DELETE FROM cv_ats_history WHERE user_id=?", (session["user_id"],))
    flash("Se borró el historial de tests ATS.")
    return redirect(url_for("my_cv"))

@app.route("/my-cv/delete", methods=["POST"])
@login_required
def delete_cv():
    with db() as con:
        cv = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?", (session["user_id"],)).fetchone()
        con.execute("DELETE FROM user_cvs WHERE user_id=?", (session["user_id"],))
        con.execute("UPDATE user_preferences SET job_titles='',keywords='',sectors='',cv_profile_hash=NULL WHERE user_id=?", (session["user_id"],))
    if cv:
        f = PRIVATE_UPLOAD_DIR / cv["stored_name"]
        if f.exists():
            f.unlink()
    flash("Tu CV y el texto extraído fueron eliminados de tu perfil.")
    return redirect(url_for("my_cv"))


def send_password_reset_email(recipient, reset_url):
    host = os.environ.get("SMTP_HOST")
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    sender = os.environ.get("SMTP_FROM", user or "")
    missing = [name for name, value in (("SMTP_HOST", host), ("SMTP_USER", user),
                                         ("SMTP_PASSWORD", password), ("SMTP_FROM", sender)) if not value]
    if missing:
        raise ValueError("Falta configurar: " + ", ".join(missing))
    msg = EmailMessage()
    msg["Subject"] = "Recuperación de contraseña - JobFinder PY"
    msg["From"] = sender
    msg["To"] = recipient
    msg.set_content(
        "Recibimos una solicitud para restablecer tu contraseña de JobFinder PY. "
        "Abrí este enlace dentro de los próximos 30 minutos:\n\n"
        + reset_url
        + "\n\nSi no solicitaste este cambio, ignorá este mensaje."
    )
    port = int(os.environ.get("SMTP_PORT", "587"))
    security = os.environ.get("SMTP_SECURITY", "starttls").strip().lower()
    if security not in ("starttls", "ssl", "none"):
        raise ValueError("SMTP_SECURITY debe ser starttls, ssl o none")
    smtp_class = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    smtp_kwargs = {"context": ssl.create_default_context()} if security == "ssl" else {}
    with smtp_class(host, port, timeout=20, **smtp_kwargs) as server:
        if security == "starttls":
            server.starttls(context=ssl.create_default_context())
        server.login(user, password)
        server.send_message(msg)
    return True

@app.route("/forgot-password", methods=["GET","POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email","").strip().lower()
        with db() as con:
            user = con.execute("SELECT id,email FROM users WHERE lower(email)=?", (email,)).fetchone()
            if user:
                raw_token = secrets.token_urlsafe(32)
                token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
                expires = (datetime.utcnow() + __import__("datetime").timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
                con.execute("INSERT INTO password_resets(user_id,token_hash,expires_at) VALUES(?,?,?)",
                            (user["id"], token_hash, expires))
                reset_url = url_for("reset_password", token=raw_token, _external=True)
                try:
                    sent = send_password_reset_email(user["email"], reset_url)
                except Exception:
                    sent = False
                    app.logger.exception("Password reset email failed for user_id=%s", user["id"])
        flash("Si el correo está registrado y el envío está configurado, recibirás un enlace para restablecer tu contraseña.")
        return redirect(url_for("login"))
    return render_template("forgot_password.html")

@app.route("/reset-password/<token>", methods=["GET","POST"])
def reset_password(token):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with db() as con:
        reset = con.execute("""SELECT * FROM password_resets WHERE token_hash=? AND used=0
            AND expires_at > ? ORDER BY id DESC LIMIT 1""",
            (token_hash, datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))).fetchone()
        if not reset:
            flash("El enlace no es válido o venció. Solicitá uno nuevo.")
            return redirect(url_for("forgot_password"))
        if request.method == "POST":
            password = request.form.get("password","")
            confirm = request.form.get("confirm_password","")
            if len(password) < 8 or password != confirm:
                flash("La contraseña debe tener al menos 8 caracteres y ambas deben coincidir.")
                return render_template("reset_password.html", token=token)
            salt,digest = hash_password(password)
            con.execute("UPDATE users SET password_salt=?,password_hash=? WHERE id=?",
                        (salt,digest,reset["user_id"]))
            con.execute("UPDATE password_resets SET used=1 WHERE user_id=?",(reset["user_id"],))
            flash("Contraseña actualizada. Ya podés ingresar.")
            return redirect(url_for("login"))
    return render_template("reset_password.html", token=token)

@app.route("/onboarding", methods=["GET","POST"])
@login_required
def onboarding():
    if request.method == "POST":
        mode = request.form.get("setup_mode","manual")
        if mode == "cv":
            upload = request.files.get("cv_file")
            if not upload or not upload.filename:
                flash("Seleccioná tu CV o elegí configurar las preferencias manualmente.")
                return redirect(url_for("onboarding"))
            original = secure_filename(upload.filename)
            ext = Path(original).suffix.lower()
            if ext not in CV_ALLOWED_EXTENSIONS:
                flash("Formato no admitido. Usá PDF con texto, DOCX o TXT.")
                return redirect(url_for("onboarding"))
            stored = f"{session['user_id']}_{uuid.uuid4().hex}{ext}"
            destination = PRIVATE_UPLOAD_DIR / stored
            upload.save(destination)
            try:
                extracted = extract_cv_text(destination, ext)
                if len(extracted.strip()) < 30:
                    raise ValueError("No se pudo leer suficiente texto. Probá con un PDF con texto seleccionable.")
                skills = detect_cv_skills(extracted)
                profile = build_cv_profile(extracted, skills)
                profile, ai_notice = enhance_cv_profile_with_ai(extracted, profile)
                onboarding_location = request.form.get("location", "Paraguay").strip() or "Paraguay"
                onboarding_modalities = ", ".join(normalize_modalities(request.form.getlist("modality")))
                with db() as con:
                    old = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?",(session["user_id"],)).fetchone()
                    con.execute("""INSERT INTO user_cvs(user_id,original_name,stored_name,extracted_text,skills)
                        VALUES(?,?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
                        original_name=excluded.original_name,stored_name=excluded.stored_name,
                        extracted_text=excluded.extracted_text,skills=excluded.skills,uploaded_at=CURRENT_TIMESTAMP""",
                        (session["user_id"],original,stored,extracted,", ".join(skills)))
                    con.execute("UPDATE user_preferences SET job_titles=?,keywords=?,sectors=?,location=?,modality=?,cv_profile_hash=? WHERE user_id=?",
                        (", ".join(profile["roles"]), ", ".join(profile["keywords"]), ", ".join(profile["sectors"]), onboarding_location, onboarding_modalities, cv_text_fingerprint(extracted),session["user_id"]))
                if old:
                    oldfile=PRIVATE_UPLOAD_DIR/old["stored_name"]
                    if oldfile.exists() and oldfile.name != stored: oldfile.unlink()
                session["onboarding_done"]=True
                flash("CV analizado y preferencias de búsqueda completadas desde este currículum.")
                if ai_notice:
                    flash(ai_notice)
                return redirect(url_for("dashboard"))
            except Exception as exc:
                if destination.exists(): destination.unlink()
                flash(f"No se pudo analizar el CV: {exc}")
                return redirect(url_for("onboarding"))
        # Manual setup, with optional skip.
        if mode == "manual":
            job_titles = request.form.get("job_titles", "").strip()
            keywords = request.form.get("keywords", "").strip()
            if not job_titles and not keywords:
                flash("Ingresá al menos un cargo o una palabra clave, o cargá tu currículum para analizarlo.")
                return redirect(url_for("onboarding"))
            with db() as con:
                con.execute("""UPDATE user_preferences SET job_titles=?,keywords=?,sectors=?,location=?,modality=?,remote_allowed=?
                    WHERE user_id=?""",
                    (job_titles,keywords,request.form.get("sectors",""),
                     request.form.get("location",""),", ".join(normalize_modalities(request.form.getlist("modality"))),
                     1 if request.form.get("remote_allowed")=="on" else 0,session["user_id"]))
            session["onboarding_done"]=True
            flash("Tu perfil de búsqueda quedó configurado.")
            return redirect(url_for("dashboard"))
        flash("Configurá tu búsqueda manualmente o analizá tu CV para continuar.")
        return redirect(url_for("onboarding"))
    with db() as con:
        pref = con.execute("SELECT location,modality FROM user_preferences WHERE user_id=?", (session["user_id"],)).fetchone()
    return render_template("onboarding.html", selected_modalities=normalize_modalities(pref["modality"] if pref else ""),
                           preferred_location=(pref["location"] if pref and pref["location"] else "Paraguay"))

@app.route("/")
def index():
    # JobFinder abre directamente el panel; el control de acceso deriva a login
    # cuando no existe una sesión autenticada.
    return redirect(url_for("dashboard"))

def rank_vacancies_with_ai(pref, vacancies, model, search_query=""):
    """Re-rank filtered candidates in bounded batches using the local model or configured AI API."""
    if not vacancies:
        return {}
    base_url = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
    profile = {
        "roles": [x.strip() for x in (pref["job_titles"] or "").split(",") if x.strip()][:12],
        "skills": [x.strip() for x in (pref["keywords"] or "").split(",") if x.strip()][:24],
        "areas": [x.strip() for x in (pref["sectors"] or "").split(",") if x.strip()][:8],
    }
    query_terms = [fold_text(word) for word in (search_query or "").split() if word]
    def query_hits(v):
        title_text = fold_text(v.get("title", ""))
        all_text = fold_text(" ".join(str(v.get(k) or "") for k in ("title", "company", "description", "sector")))
        return (sum(term in all_text for term in query_terms), sum(term in title_text for term in query_terms))
    all_candidates = [{"id": int(v["id"]), "title": v.get("title"), "company": v.get("company"),
                       "location": v.get("location"), "modality": v.get("modality"),
                       "sector": v.get("sector"),
                       "description": str(v.get("description") or "")[:420]}
                      for v in sorted(vacancies, key=lambda item: (query_hits(item), item.get("combined_score", 0)), reverse=True)[:36]]
    schema = {"type": "object", "properties": {"matches": {"type": "array", "items": {
        "type": "object", "properties": {"id": {"type": "integer"}, "score": {"type": "integer"}, "reason": {"type": "string"}},
        "required": ["id", "score", "reason"], "additionalProperties": False}}},
        "required": ["matches"], "additionalProperties": False}
    result = {}
    batch_size = 12
    for offset in range(0, len(all_candidates), batch_size):
        candidates = all_candidates[offset:offset + batch_size]
        prompt = ("Actuás como reclutador en Paraguay. Compará cada vacante con ESTE perfil laboral, sin exigir que el título sea idéntico. "
                  "Los cargos objetivo del perfil tienen prioridad: compara primero la función principal y las tareas reales del aviso con esos cargos. "
                  "Las habilidades y herramientas son evidencia secundaria, no sustituyen la coincidencia de función. Una palabra compartida o una coincidencia "
                  "incidental de sector no vuelve relevante un puesto cuyas tareas principales pertenecen a otra profesión. No infieras que una persona desea "
                  "un cargo solo porque podría hacer alguna tarea. No uses catálogos fijos de profesiones ni equivalencias ocupacionales predefinidas. "
                  "Reconocé variantes semánticas y habilidades transferibles únicamente cuando la descripción demuestre relación directa con la trayectoria "
                  "o los cargos buscados. Si las funciones principales son de otra profesión, puntuá por debajo de 55 aunque comparta herramientas. "
                  "Reservá 65 a 100 para coincidencias claras o transferibles respaldadas por las tareas del aviso. Considerá país, localidad, modalidad "
                  "y seniority declarados. No infieras esos datos de la ubicación del portal ni inventes coincidencias. "
                  "Devolvé una puntuación entera de 0 a 100 y una razón breve en español. "
                  "Incluí todos los IDs sin cambiarlos. Consulta concreta del usuario: " + (search_query or "sin consulta adicional") +
                  ". Perfil: " + json.dumps(profile, ensure_ascii=False) +
                  " Vacantes: " + json.dumps(candidates, ensure_ascii=False))
        try:
            if model:
                response = requests.post(f"{base_url}/api/chat", json={"model": model, "stream": False, "format": schema,
                    "messages": [{"role": "system", "content": "Respondé solo con el objeto JSON requerido. No expandas ni inventes datos."},
                                 {"role": "user", "content": prompt}], "options": {"temperature": 0}}, timeout=(4, 40))
                response.raise_for_status()
                output = json.loads(response.json().get("message", {}).get("content", ""))
            else:
                api_key = os.environ.get("OPENAI_API_KEY", "").strip()
                if not api_key:
                    return result
                response = requests.post("https://api.openai.com/v1/responses", json={
                    "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"), "store": False,
                    "instructions": "Actuás como reclutador en Paraguay. Evaluá con rigor usando funciones, habilidades demostradas y ubicación. No inventes coincidencias. Respondé solo según el esquema.",
                    "input": prompt, "text": {"format": {"type": "json_schema", "name": "vacancy_matches", "strict": True, "schema": schema}},
                    "max_output_tokens": 700,
                }, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, timeout=(5, 45))
                response.raise_for_status()
                body = response.json()
                output_text = "".join(block.get("text", "") for item in body.get("output", [])
                                      if item.get("type") == "message" and item.get("role") == "assistant"
                                      for block in item.get("content", []) if block.get("type") == "output_text")
                output = json.loads(output_text)
            allowed = {int(v["id"]) for v in candidates}
            for item in output.get("matches", []):
                try:
                    vacancy_id = int(item.get("id"))
                    if vacancy_id in allowed:
                        result[vacancy_id] = (max(0, min(100, int(item.get("score", 0)))),
                                              re.sub(r"\s+", " ", str(item.get("reason", ""))).strip()[:160])
                except (TypeError, ValueError):
                    continue
        except Exception:
            app.logger.exception("Falló el ranking de vacantes con IA")
            break
    return result

def schedule_ai_vacancy_ranking(user_id, pref, vacancies, model, search_query=""):
    profile = {key: pref[key] or "" for key in ("job_titles", "keywords", "sectors")}
    payload = {"ranker_version": 5, "user": user_id, "profile": profile, "query": search_query,
               "vacancies": [(int(v["id"]), v.get("title"), v.get("published_date"), v.get("last_verified_at"),
                              v.get("discovery_queries"),
                              hashlib.sha256(str(v.get("description") or "").encode("utf-8")).hexdigest())
                             for v in vacancies]}
    key = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    with ai_rank_lock:
        # Reap old results so the in-memory cache remains small during long sessions.
        cutoff = time.time() - 6 * 60 * 60
        for old_key, (_, _, completed_at) in list(ai_rank_cache.items()):
            if completed_at < cutoff:
                ai_rank_cache.pop(old_key, None)
        cached = ai_rank_cache.get(key)
        if cached and cached[0] == user_id:
            return key, cached[1], False
        if key in ai_rank_pending:
            return key, None, True
        ai_rank_pending[key] = user_id

    pref_snapshot = dict(pref)
    vacancy_snapshot = [dict(v) for v in vacancies]
    def worker():
        try:
            result = rank_vacancies_with_ai(pref_snapshot, vacancy_snapshot, model, search_query)
        except Exception:
            app.logger.exception("Falló el análisis de vacantes en segundo plano")
            result = {}
        with ai_rank_lock:
            ai_rank_cache[key] = (user_id, result, time.time())
            ai_rank_pending.pop(key, None)
    Thread(target=worker, name="jobfinder-ai-ranking", daemon=True).start()
    return key, None, True

@app.route("/ai/ranking-status/<rank_key>")
@login_required
def ai_ranking_status(rank_key):
    with ai_rank_lock:
        cached = ai_rank_cache.get(rank_key)
        pending_user = ai_rank_pending.get(rank_key)
    if cached and cached[0] == session["user_id"]:
        return jsonify({"done": True})
    if pending_user == session["user_id"]:
        return jsonify({"done": False})
    return jsonify({"done": True})

@app.route("/dashboard")
@login_required
def dashboard():
    q = request.args.get("q", "").strip()
    view_mode = "aggregate" if request.args.get("view") == "aggregate" else "individual"
    sector = request.args.get("sector", "")
    modality = request.args.get("modality", "")
    sort_by = request.args.get("sort", "match")
    recency = request.args.get("recency", "28days")
    # La búsqueda asistida por IA queda activa por defecto y no depende de una casilla
    # que se pierda al cambiar filtros o volver a entrar al dashboard.
    ai_match = True
    ai_match_notice = ""
    ai_rank_key = ""
    ai_search_pending = False
    ai_search_model = local_ollama_model()
    ai_search_available = bool(ai_search_model or os.environ.get("OPENAI_API_KEY", "").strip())
    city = request.args.get("city", "").strip()
    today = date.today()
    city_options = []
    last_refresh, refresh_summary = get_refresh_state()
    latest_new_vacancies = get_latest_individual_new_count()
    with db() as con:
        pref = sync_cv_search_profile(con,session["user_id"])
        has_resume = con.execute("SELECT 1 FROM user_cvs WHERE user_id=?", (session["user_id"],)).fetchone()
        has_search_profile = bool(pref and any(
            (pref[field] or "").strip() for field in ("job_titles", "keywords")
        ))
        preferred_modalities = normalize_modalities(pref["modality"] if pref else "")
    if has_search_profile and (refresh_due(last_refresh) or user_refresh_due(session.get("user_id"))):
        start_background_refresh(session.get("user_id"))
    last_refresh, refresh_summary = get_refresh_state()
    refresh_running = refresh_lock.locked()
    progress_snapshot = dict(refresh_progress)
    with db() as con:
        pref = sync_cv_search_profile(con,session["user_id"])
        if pref and not q:
            q = ""
        # personal preferences applied to shared vacancy catalog

        sql = """SELECT v.*, s.name AS source_name,
                 (SELECT COUNT(*) FROM applications a WHERE a.vacancy_id=v.id) AS application_count,
                 (SELECT a.status FROM applications a WHERE a.vacancy_id=v.id AND a.user_id=? ORDER BY a.id DESC LIMIT 1) AS personal_status
                 FROM vacancies v LEFT JOIN sources s ON s.id=v.source_id
                 WHERE v.source_id IS NOT NULL"""
        args = [session["user_id"]]
        city_options = sorted({
            str(row[0]).split(",")[0].strip() for row in con.execute(
                "SELECT DISTINCT location, title, description, source_url, application_url FROM vacancies WHERE location IS NOT NULL AND trim(location)!=''"
            ).fetchall()
            if is_paraguay_vacancy(row["title"], row["source_url"] or row["application_url"], row["description"], row["location"])
            and str(row["location"]).split(",")[0].strip().casefold() not in ("paraguay", "paraguay (confirmar ubicación)", "varias localidades")
        })
        if sector:
            sql += " AND v.sector=?"; args.append(sector)
        # No excluir vacantes por las preferencias iniciales: el catálogo se comparte
        # y se ordena por compatibilidad individual para evitar paneles vacíos.
        sql += " ORDER BY CASE WHEN v.published_date IS NOT NULL AND v.published_date != '' THEN 0 ELSE 1 END, v.published_date DESC, v.discovered_at DESC, v.created_at DESC, v.id DESC"
        # Convert SQLite rows to dictionaries because downstream dashboard helpers
        # use both mapping access (row["field"]) and dict helpers such as .get().
        all_rows = [dict(row) for row in con.execute(sql, args).fetchall()]
        # El catálogo del panel se limita a oportunidades y portales vinculados a Paraguay.
        all_rows = [v for v in all_rows if is_paraguay_vacancy(
            v["title"], v["source_url"] or v["application_url"], v["description"], v["location"])]
        if view_mode == "aggregate":
            vacancies = [v for v in all_rows if (v["status"] or "Nueva") not in ("Cerrada", "Vencida") and
                         is_aggregate_listing(v["title"], v["source_url"] or v["application_url"])]
        else:
            vacancies = [v for v in all_rows if (v["status"] or "Nueva") not in ("Cerrada", "Vencida", "No verificada") and
                         is_individual_vacancy(v["title"], v["source_url"] or v["application_url"])]
            # Keep the main feed focused on new opportunities. Once a user moves
            # a vacancy past "Para postular", it stays in Mis postulaciones.
            vacancies = [v for v in vacancies if v["personal_status"] in (None, "Para postular")]
        has_explicit_search = bool(q or sector or city or modality)
        if not has_search_profile and not has_explicit_search:
            vacancies = []
        # Token search ignores accents and requires every word to match somewhere in
        # the listing, so queries like "analista datos" work across title + details.
        def normalized(value):
            import unicodedata
            value = unicodedata.normalize("NFKD", str(value or "").casefold())
            return "".join(ch for ch in value if not unicodedata.combining(ch))
        requested_roles = [role.strip() for role in (pref["job_titles"] or "").split(",") if role.strip()] if pref else []
        preferred_skills = [normalized(term.strip()) for term in (pref["keywords"] or "").split(",")
                            if len(normalized(term.strip())) >= 3] if pref else []
        profile_stop_words = {"de", "del", "la", "las", "el", "los", "en", "y", "para", "con", "por", "a", "un", "una", "the", "and", "of", "in", "for"}
        def aggregate_matches_profile(row):
            haystack = normalized(" ".join(str(row[key] or "") for key in ("title", "description", "source_url", "application_url")))
            title = normalized(row["title"] or "")
            if any(role_title_match_score(role, title) >= 28 for role in requested_roles) or any(
                    normalized(role) and normalized(role) in haystack for role in requested_roles):
                return True
            title_words = set(re.findall(r"[a-z0-9]+", title)) - profile_stop_words
            portal_words = set(re.findall(r"[a-z0-9]+", normalized(" ".join(str(row[key] or "") for key in ("source_url", "application_url"))))) - profile_stop_words
            generic_role_words = {"analista", "analyst", "tecnico", "tecnica", "especialista", "senior", "junior", "asistente", "assistant", "manager", "coordinador", "coordinadora", "profesional"}
            for role in requested_roles:
                role_words = set(re.findall(r"[a-z0-9]+", normalized(role))) - profile_stop_words
                role_core = role_words - generic_role_words
                overlap = len(role_core & (title_words | portal_words))
                if role_core and overlap and overlap / len(role_core) >= .5:
                    return True
            skill_hits = [skill for skill in set(preferred_skills) if len(skill) >= 5 and skill in haystack]
            return len(skill_hits) >= 2 or any(len(skill) >= 12 for skill in skill_hits)
        if view_mode == "aggregate" and not has_explicit_search:
            vacancies = [v for v in vacancies if aggregate_matches_profile(v)]
        tokens = [normalized(part) for part in q.split() if part]
        if tokens:
            query_canonical = _canonical_role_tokens(q)
            def matches_query(v):
                haystack = normalized(" ".join(str(v[k] or "") for k in ("title", "company", "description", "sector", "location")))
                if all(token in haystack for token in tokens):
                    return True
                if query_canonical:
                    title_can = _canonical_role_tokens(v["title"] or "")
                    if query_canonical <= title_can:
                        return True
                return False
            vacancies = [v for v in vacancies if matches_query(v)]
        role_match_scores = {}
        vacancy_skill_hits = {}
        if (requested_roles or preferred_skills) and vacancies and view_mode == "individual":
            all_skills = [term.strip() for term in (pref["keywords"] or "").split(",") if term.strip()] if pref else []
            req_groups = set()
            req_specialties = set()
            for role in requested_roles:
                rtoks = _canonical_role_tokens(role)
                req_groups.update(_token_function_groups(rtoks))
                req_specialties.update(rtoks - GENERIC_ROLE_WORDS)
            scored_vacancies = []
            for vacancy in vacancies:
                title_text = normalized(vacancy["title"])
                context_text = normalized(" ".join(str(vacancy[k] or "") for k in ("description", "sector")))
                listing_text = title_text + " " + context_text
                title_role_score = max((role_title_match_score(role, title_text) for role in requested_roles), default=0)
                distinctive_hits = count_distinctive_skill_hits(all_skills, listing_text)
                title_skill_hits = count_distinctive_skill_hits(all_skills, title_text)
                skill_hits = len(distinctive_hits)
                vacancy_skill_hits[vacancy["id"]] = skill_hits
                title_tokens = _canonical_role_tokens(title_text)
                title_groups = _token_function_groups(title_tokens)
                has_specialty_overlap = bool(req_specialties and (title_tokens & req_specialties))
                conflicting_function = bool(
                    req_groups and title_groups and not (req_groups & title_groups)
                    and not has_specialty_overlap
                )
                if title_role_score >= 45:
                    skill_bonus = min(15, skill_hits * 5)
                    relevance = min(100, title_role_score + skill_bonus)
                    role_match_scores[vacancy["id"]] = relevance
                    scored_vacancies.append(vacancy)
                elif not conflicting_function and (len(title_skill_hits) >= 1 or skill_hits >= 1):
                    skill_score = min(72, 40 + len(title_skill_hits) * 14 + skill_hits * 8)
                    role_match_scores[vacancy["id"]] = skill_score
                    scored_vacancies.append(vacancy)
            # Never discard explicit user search results; when browsing default feed,
            # prefer matched vacancies and fall back to catalog if strict filter emptied it.
            if not has_explicit_search and scored_vacancies:
                vacancies = scored_vacancies
        if preferred_modalities and not modality and not has_explicit_search and view_mode == "individual":
            filtered_mod = [v for v in vacancies if (
                not (v["modality"] or "").strip()
                or fold_text(v["modality"]).strip() in ("no informada", "no informado", "a convenir", "varias modalidades")
                or matches_preferred_modalities(v["modality"], f"{v['title'] or ''} {v['description'] or ''}", preferred_modalities)
            )]
            if filtered_mod:
                vacancies = filtered_mod
        if modality and view_mode == "individual":
            wanted = normalized(modality)
            stem = "remot" if wanted.startswith("remot") else ("hibrid" if wanted.startswith("hibrid") else wanted)
            vacancies = [v for v in vacancies if stem in normalized(f"{v['modality'] or ''} {v['title'] or ''}")]
        if city and view_mode == "individual":
            wanted_city = normalized(city)
            vacancies = [v for v in vacancies if wanted_city in normalized(v["location"])]
        recency_days = {"7days": 7, "14days": 14, "28days": 28}.get(recency, 28)
        cutoff = today - timedelta(days=recency_days - 1)
        if view_mode == "individual":
            def is_within_recency(v):
                pub = parse_public_date(v["published_date"])
                if pub:
                    return cutoff <= pub <= today
                disc = parse_public_date(str(v.get("discovered_at") or "")[:10])
                if disc:
                    return cutoff <= disc <= today
                return bool("source-active-feed" in str(v.get("discovery_queries") or ""))
            vacancies = [v for v in vacancies if is_within_recency(v)]
        # Oculta avisos vencidos incluso cuando todavía conservan estado "Nueva".
        if view_mode == "individual":
            vacancies = [v for v in vacancies if not v["expiry_date"] or
                         (str(v["expiry_date"])[:10] >= today.isoformat())]
        def reported_recent(vacancy):
            age = reported_listing_age_days(" ".join(
                str(vacancy[key] or "") for key in ("title", "description", "published_date")), strict=True)
            return age is None or age <= recency_days
        if view_mode == "individual":
            vacancies = [v for v in vacancies if reported_recent(v)]
        pref_row = pref
        profile_terms = []
        if pref_row:
            for field in ("job_titles", "keywords"):
                profile_terms.extend([x.strip().lower() for x in (pref_row[field] or "").split(",") if x.strip()])
        enriched = []
        preferred_location = (pref_row["location"] or "") if pref_row else ""
        preferred_city_terms = [
            normalized(part.strip()) for part in re.split(r"[,;/|]", preferred_location)
            if len(normalized(part.strip())) >= 4 and normalized(part.strip()) not in ("paraguay", "remoto", "remota")
        ]
        for v in vacancies:
            item = dict(v)
            haystack = normalized(" ".join(str(item.get(k) or "") for k in ("title","description","sector","company")))
            profile_hits = [term for term in set(profile_terms) if _term_in_text(term, haystack)]
            keyword_score = round(100 * len(profile_hits) / max(1, len(set(profile_terms)))) if profile_terms else 0
            role_score = role_match_scores.get(item["id"], 0)
            profile_score = round(role_score * .8 + keyword_score * .2) if role_score else keyword_score
            item["role_score"] = role_score
            item["profile_skill_hits"] = vacancy_skill_hits.get(item["id"], 0)
            item["profile_score"] = profile_score
            location_text = normalized(item.get("location") or "")
            location_score = 10 if preferred_city_terms and any(term in location_text for term in preferred_city_terms) else 0
            item["location_score"] = location_score
            item["combined_score"] = min(100, profile_score + location_score)
            enriched.append(item)
        if view_mode == "individual" and enriched:
            # Deduplicate identical reposts (same title + company across cities), keeping highest score / most recent.
            deduped = {}
            for item in sorted(enriched, key=lambda x: (x["combined_score"], x.get("published_date") or "", x.get("id") or 0), reverse=True):
                dedup_key = (normalized(item.get("title") or ""), normalized(item.get("company") or ""))
                if dedup_key not in deduped:
                    deduped[dedup_key] = item
            enriched = list(deduped.values())
        if view_mode == "individual":
            if ai_search_available and has_search_profile and enriched:
                ai_rank_key, ai_matches, ai_search_pending = schedule_ai_vacancy_ranking(
                    session["user_id"], pref_row, enriched, ai_search_model, q)
                if ai_search_pending:
                    ai_match_notice = "La IA está comparando este grupo de vacantes; el dashboard se actualizará al terminar."
                elif ai_matches:
                    for item in enriched:
                        match = ai_matches.get(item["id"])
                        if match:
                            item["ai_score"], item["ai_reason"] = match
                            item["combined_score"] = min(100, round(item["profile_score"] * .25 + item["ai_score"] * .75) + item.get("location_score", 0))
                    enriched = [item for item in enriched if item.get("ai_score") is None or item["ai_score"] >= 55]
                    ai_match_notice = ("Llama local comparó las vacantes con tus preferencias." if ai_search_model
                                       else "La IA comparó las vacantes con tus preferencias.")
                else:
                    ai_match_notice = "Mostrando vacantes ordenadas según los cargos y habilidades de tu perfil."
            elif not has_search_profile:
                ai_match_notice = "Cargá tu CV o completá tus preferencias para encontrar vacantes acordes a tu perfil."
            else:
                ai_match_notice = "No hay un proveedor de IA disponible; se muestran coincidencias por perfil. Inicia JobFinder con run_windows.bat y conexión a Internet para preparar Ollama."
        if sort_by == "recent":
            vacancies = sorted(enriched, key=lambda item: (item.get("published_date") or "", item.get("discovered_at") or "", item.get("id") or 0), reverse=True)
        else:
            vacancies = sorted(enriched, key=lambda item: (item["combined_score"], item.get("published_date") or "", item.get("discovered_at") or "", item.get("id") or 0), reverse=True)
        stats = {
            "available": con.execute("""SELECT COUNT(*) FROM vacancies
                WHERE status NOT IN ('Cerrada','Vencida','No verificada') AND (expiry_date IS NULL OR expiry_date='' OR expiry_date>=?)""",
                (today.isoformat(),)).fetchone()[0],
            "new": con.execute("SELECT COUNT(*) FROM vacancies WHERE status='Nueva'").fetchone()[0],
            "applications": con.execute("SELECT COUNT(*) FROM applications WHERE user_id=?", (session["user_id"],)).fetchone()[0],
            "active_applications": con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND status NOT IN ('No me interesa','Rechazado','Cancelado','Cerrada','Vencida','Seleccionado')", (session["user_id"],)).fetchone()[0],
            "in_review": con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND status IN ('Postulado','Preparando postulación','Prueba técnica')", (session["user_id"],)).fetchone()[0],
            "interviews": con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND status='Entrevista'", (session["user_id"],)).fetchone()[0],
            "sources": con.execute("SELECT COUNT(*) FROM sources").fetchone()[0]
        }
        aggregate_rows = con.execute("SELECT title,description,source_url,application_url,status,source_id FROM vacancies").fetchall()
        aggregate_count = sum(1 for row in aggregate_rows
                              if row["source_id"] is not None and
                              (row["status"] or "Nueva") not in ("Cerrada", "Vencida") and
                              is_aggregate_listing(row["title"], row["source_url"] or row["application_url"]) and
                              is_paraguay_vacancy(row["title"], row["source_url"] or row["application_url"], row["description"]) and
                              has_search_profile and aggregate_matches_profile(row))
        individual_cutoff = today - timedelta(days=27)
        individual_count = 0
        if has_search_profile:
            all_skills_count = [term.strip() for term in (pref["keywords"] or "").split(",") if term.strip()] if pref else []
            for row in all_rows:
                if (row["status"] or "Nueva") in ("Cerrada", "Vencida", "No verificada"):
                    continue
                if row["personal_status"] not in (None, "Para postular"):
                    continue
                if not is_individual_vacancy(row["title"], row["source_url"] or row["application_url"]):
                    continue
                if not profile_listing_match(row["title"], row["description"], requested_roles, all_skills_count):
                    continue
                published = parse_public_date(row["published_date"])
                expiry = parse_public_date(row["expiry_date"])
                active_feed = "source-active-feed" in str(row.get("discovery_queries") or "")
                if ((not published and not active_feed) or
                    (published and (published < individual_cutoff or published > today)) or
                    (expiry and expiry < today)):
                    continue
                reported_age = reported_listing_age_days(" ".join(
                    str(row[key] or "") for key in ("title", "description", "published_date")), strict=True)
                if reported_age is None or reported_age <= 28:
                    individual_count += 1
        # La insignia de la pestaña activa coincide con las tarjetas visibles.
        if view_mode == "individual":
            individual_count = len(vacancies)
        elif view_mode == "aggregate":
            aggregate_count = len(vacancies)
        tracked_applications_count = con.execute("""SELECT COUNT(*) FROM applications
            WHERE user_id=? AND status NOT IN ('Para postular','No me interesa','Cerrada','Vencida')""",
            (session["user_id"],)).fetchone()[0]
        recent_applications = con.execute("""SELECT a.id,a.status,a.applied_at,v.title,v.company
            FROM applications a JOIN vacancies v ON v.id=a.vacancy_id
            WHERE a.user_id=? ORDER BY a.id DESC LIMIT 5""", (session["user_id"],)).fetchall()
        sector_options = sorted({
            str(row[0]).strip() for row in con.execute(
                "SELECT DISTINCT sector FROM vacancies WHERE sector IS NOT NULL AND trim(sector)!='' AND sector!='Bolsa en conjunto'"
            ).fetchall()
            if str(row[0]).strip()
        } | {
            s.strip() for s in ((pref["sectors"] if pref else "") or "").split(",") if s.strip()
        })
        completion_items = [bool(has_resume), bool(pref and (pref["job_titles"] or "").strip()),
                            bool(pref and (pref["keywords"] or "").strip()), bool(pref and (pref["sectors"] or "").strip()),
                            bool(pref and (pref["location"] or "").strip()), bool(pref and (pref["modality"] or "").strip())]
        profile_completion = round(100 * sum(completion_items) / len(completion_items))
        if not completion_items[0]:
            profile_next_step, profile_next_url = "Subí y analizá tu currículum", url_for("my_cv")
        elif not completion_items[1] or not completion_items[2] or not completion_items[3]:
            profile_next_step, profile_next_url = "Completá tus preferencias de búsqueda", url_for("preferences")
        elif not completion_items[4] or not completion_items[5]:
            profile_next_step, profile_next_url = "Agregá tu ubicación preferida", url_for("preferences")
        else:
            profile_next_step, profile_next_url = "Revisá tus oportunidades recomendadas", "#recommended-jobs"
    return render_template("index.html", vacancies=vacancies, stats=stats, q=q, sector=sector,
                           modality=modality, sort_by=sort_by, recency=recency, city=city,
                           ai_match=ai_match, ai_search_available=ai_search_available, ai_match_notice=ai_match_notice,
                           ai_rank_key=ai_rank_key, ai_search_pending=ai_search_pending,
                           city_options=city_options, sector_options=sector_options, last_refresh=last_refresh,
                           refresh_summary=refresh_summary, refresh_running=refresh_running,
                           latest_new_vacancies=latest_new_vacancies,
                           refresh_progress=progress_snapshot, recent_applications=recent_applications,
                           profile_completion=profile_completion, profile_next_step=profile_next_step,
                           has_search_profile=has_search_profile,
                           view_mode=view_mode, aggregate_count=aggregate_count,
                           profile_next_url=profile_next_url, pref=pref,
                           selected_modalities=preferred_modalities, preference_modal=True,
                           individual_count=individual_count,
                           tracked_applications_count=tracked_applications_count)



LOCAL_TERMS = ("paraguay", "asunción", "asuncion", "central", "san lorenzo", "luque", "fernando de la mora")

ROLE_STOP_WORDS = {
    "de", "del", "la", "las", "el", "los", "en", "y", "e", "o", "para", "con", "por",
    "a", "un", "una", "the", "and", "of", "in", "for", "to", "with", "at", "by", "or",
}
GENERIC_ROLE_WORDS = {
    "analista", "analyst", "tecnico", "tecnica", "especialista", "specialist",
    "senior", "sr", "ssr", "junior", "jr", "semi", "asistente", "assistant",
    "auxiliar", "manager", "gerente", "jefe", "jefa", "lider", "lead", "head",
    "director", "directora", "coordinador", "coordinadora", "supervisor", "supervisora",
    "encargado", "encargada", "responsable", "profesional", "consultor", "consultora",
    "ejecutivo", "ejecutiva", "operativo", "operativa", "pasante", "trainee", "intern",
    "remoto", "remota", "remote", "work", "trabajo", "paraguay", "asuncion", "temporal",
}
BILINGUAL_TOKEN_MAP = {
    "data": "datos", "analytics": "datos", "analytical": "analitico",
    "analyst": "analista", "intelligence": "inteligencia", "business": "negocio",
    "engineer": "ingeniero", "engineering": "ingenieria",
    "developer": "desarrollador", "programmer": "programador",
    "support": "soporte", "assistant": "auxiliar", "intern": "pasante",
    "sales": "ventas", "commercial": "comercial",
    "finance": "finanzas", "financial": "finanzas",
    "accounting": "contable", "accountant": "contable",
    "operations": "operaciones", "systems": "sistemas", "system": "sistemas",
    "database": "datos", "databases": "datos", "db": "datos", "dba": "datos",
    "it": "ti", "manager": "gerente", "lead": "lider", "chief": "jefe", "head": "jefe",
    "specialist": "especialista", "consultant": "consultor", "architect": "arquitecto",
    "coordinator": "coordinador", "executive": "ejecutivo",
    "seller": "vendedor", "salesperson": "vendedor", "representative": "representante",
    "junior": "jr", "senior": "sr", "scientist": "cientifico",
    "reporting": "reportes", "reports": "reportes", "insights": "datos",
    "master": "maestros", "governance": "gobierno",
    "software": "software", "cloud": "cloud", "network": "redes", "networks": "redes",
}
ROLE_FUNCTION_GROUPS = {
    "analysis": {"analista", "cientifico", "estadistico", "especialista", "consultor", "bi"},
    "engineering": {"ingeniero", "desarrollador", "programador", "arquitecto"},
    "support_ops": {"auxiliar", "asistente", "tecnico", "operativo", "operador", "soporte", "pasante"},
    "sales_field": {"vendedor", "ejecutivo", "promotor", "asesor", "representante", "cajero", "preventista", "mercaderista", "reponedor"},
    "management": {"jefe", "gerente", "director", "supervisor", "coordinador", "lider", "encargado", "responsable"},
}
# Single-word broad terms that appear across almost every job ad and must NOT
# pull in unrelated roles on their own (they still add weight when the role matches).
GENERIC_SKILL_WORDS = {
    "excel", "word", "powerpoint", "office", "ventas", "venta", "marketing",
    "comercial", "administracion", "administrativo", "finanzas", "gestion",
    "oficina", "liderazgo", "comunicacion", "atencion", "cliente", "clientes",
    "servicio", "servicios", "trabajo", "equipo", "ingles", "espanol",
    "reportes", "informes", "datos", "negocio", "negocios", "retail", "proyectos",
}

def _canonical_role_tokens(text):
    folded = fold_text(text or "")
    # Normalize common multi-word abbreviations before tokenizing.
    folded = re.sub(r"\bbusiness\s+intelligence\b|\binteligencia\s+de\s+negocios?\b", " bi datos ", folded)
    folded = re.sub(r"\bpower\s+bi\b", " powerbi bi ", folded)
    folded = re.sub(r"\bpeople\s+analytics\b", " people datos analista ", folded)
    folded = re.sub(r"\bdata\s+analytics\b|\banalisis\s+de\s+datos\b", " datos analista ", folded)
    raw_tokens = re.findall(r"[a-z0-9]+", folded)
    canonical = set()
    for tok in raw_tokens:
        if tok in ROLE_STOP_WORDS:
            continue
        mapped = BILINGUAL_TOKEN_MAP.get(tok, tok)
        if mapped not in ROLE_STOP_WORDS:
            canonical.add(mapped)
    return canonical

def _token_function_groups(tokens):
    return {group for group, words in ROLE_FUNCTION_GROUPS.items() if tokens & words}

def _term_in_text(term, folded_text):
    clean = fold_text(term or "").strip()
    if not clean or not folded_text:
        return False
    return bool(re.search(rf"(?<![a-z0-9]){re.escape(clean)}(?![a-z0-9])", folded_text))

def is_distinctive_skill(term):
    clean = fold_text(term or "").strip()
    if not clean:
        return False
    if " " in clean:
        return len(clean) >= 6
    if clean in GENERIC_SKILL_WORDS:
        return False
    return len(clean) >= 2

def count_distinctive_skill_hits(skills, folded_text):
    hits = []
    seen = set()
    for term in (skills or []):
        clean = fold_text(term or "").strip()
        if not clean or clean in seen or not is_distinctive_skill(clean):
            continue
        seen.add(clean)
        if _term_in_text(clean, folded_text):
            hits.append(clean)
    return hits

def role_title_match_score(requested_role, title):
    """Score how closely a vacancy TITLE matches a requested role, with bilingual tokens and function-level compatibility."""
    role_folded = fold_text(requested_role or "")
    title_folded = fold_text(title or "")
    # In a title such as "Ejecutivo de ventas para informática", the words after
    # "para" describe the audience/sector, not the position being hired.
    title_folded = re.split(r"\bpara\b", title_folded, maxsplit=1)[0].strip()
    if not role_folded or not title_folded:
        return 0
    if _term_in_text(role_folded, title_folded):
        return 100
    role_tokens = _canonical_role_tokens(role_folded)
    title_tokens = _canonical_role_tokens(title_folded)
    if not role_tokens or not title_tokens:
        return 0
    role_groups = _token_function_groups(role_tokens)
    title_groups = _token_function_groups(title_tokens)
    specific_role_tokens = role_tokens - GENERIC_ROLE_WORDS
    # Compare the specialty first; broad words such as "analista" alone should
    # not make unrelated analyst roles look like a strong match.
    if specific_role_tokens:
        overlap = len(specific_role_tokens & title_tokens) / len(specific_role_tokens)
    else:
        overlap = len(role_tokens & title_tokens) / len(role_tokens)
    if overlap < 0.5:
        # Support-system duties are transferable from technical CVs even when the
        # employer labels the position as systems analyst.
        if "tecnico" in role_tokens and "soporte" in title_tokens and "tecnico" in title_tokens:
            overlap = 0.5
        else:
            return 0
    # Function-level compatibility check:
    # If the user asks for an analytical role ("Analista Comercial") and the title is
    # a sales/field role ("Vendedor Comercial", "Ejecutivo Comercial", "Operativo Comercial"),
    # reject it instead of treating shared domain word "comercial" as a role match.
    if role_groups and title_groups and not (role_groups & title_groups):
        # Allow transferable data/BI engineering roles when the requested specialty is data/BI.
        data_transferable = ("analysis" in role_groups and "engineering" in title_groups
                             and bool(specific_role_tokens & {"datos", "bi"})
                             and bool(title_tokens & {"datos", "bi"}))
        if data_transferable:
            return round(64 * overlap)
        return 0
    if role_groups and (role_groups & title_groups):
        return round(94 * overlap) if overlap >= 1.0 else round(78 * overlap)
    # Specialty matched without an explicit conflicting function word (e.g. "Data Governance").
    return round(72 * overlap)

def profile_listing_match(title, context, roles=None, skills=None):
    """Compare a vacancy to the active profile using title-first matching and distinctive skills."""
    title_text = fold_text(title or "")
    listing_text = fold_text(f"{title or ''} {context or ''}")
    role_score = max((role_title_match_score(role, title_text) for role in (roles or [])), default=0)
    if role_score >= 50:
        return True
    distinctive_hits = count_distinctive_skill_hits(skills, listing_text)
    title_skill_hits = count_distinctive_skill_hits(skills, title_text)
    # If the title didn't match a requested role, require strong technical/distinctive
    # skill evidence AND no conflicting primary function word (e.g., Vendedor/Mantenimiento).
    if not distinctive_hits:
        return False
    req_groups = set()
    req_specialties = set()
    for role in (roles or []):
        rtoks = _canonical_role_tokens(role)
        req_groups.update(_token_function_groups(rtoks))
        req_specialties.update(rtoks - GENERIC_ROLE_WORDS)
    title_tokens = _canonical_role_tokens(title_text)
    title_groups = _token_function_groups(title_tokens)
    has_specialty_overlap = bool(req_specialties and (title_tokens & req_specialties))
    if req_groups and title_groups and not (req_groups & title_groups) and not has_specialty_overlap:
        return False
    return len(title_skill_hits) >= 1 or len(distinctive_hits) >= 2

def is_relevant_listing(title, context, source_url, user_terms=None, skill_terms=None):
    """Keep listings supported by this app's user-provided roles or CV skills."""
    requested_roles = [str(x).strip() for x in (user_terms or []) if str(x).strip()]
    requested_skills = [str(x).strip() for x in (skill_terms or []) if str(x).strip()]
    if not profile_listing_match(title, context, requested_roles, requested_skills):
        return False
    # Country and city checks are handled by the geographic resolver, so legitimate
    # Paraguay-based remote roles are not rejected by a generic "remote" marker.
    return True

def set_refresh_progress(done, total, message):
    global refresh_progress
    total = max(1, total)
    refresh_progress = {"done": done, "total": total,
                        "percent": min(100, round(100 * done / total)), "message": message}

def perform_source_refresh(priority_user_id=None):
    checked = 0
    discovered = 0
    new_individual = 0
    failures = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    headers = {"User-Agent": "Mozilla/5.0 (compatible; JobFinderPY/1.0)"}
    with db() as con:
        # Consulta las fuentes registradas y guarda únicamente títulos relacionados con
        # los perfiles configurados. Los enlaces se marcan como detectados, no verificados.
        pref_sql = "SELECT user_id,job_titles,keywords FROM user_preferences ORDER BY user_id"
        pref_args = ()
        if priority_user_id is not None:
            pref_sql = "SELECT user_id,job_titles,keywords FROM user_preferences ORDER BY CASE WHEN user_id=? THEN 0 ELSE 1 END,user_id"
            pref_args = (priority_user_id,)
        profile_role_lists = []
        profile_skill_lists = []
        user_terms = []
        for pref_row in con.execute(pref_sql, pref_args).fetchall():
            roles = [x.strip().lower() for x in (pref_row["job_titles"] or "").split(",") if len(x.strip()) > 3]
            skills = [x.strip().lower() for x in (pref_row["keywords"] or "").split(",") if len(x.strip()) > 3]
            if roles:
                profile_role_lists.append(roles)
                user_terms.extend(roles)
            if skills:
                profile_skill_lists.append(skills)
        role_queries = list(dict.fromkeys(user_terms))
        skill_queries = list(dict.fromkeys(term for terms in profile_skill_lists for term in terms))
        if priority_user_id is not None:
            linkedin_pool = profile_role_lists[0][:] if profile_role_lists else []
            linkedin_skill_pool = profile_skill_lists[0][:] if profile_skill_lists else []
        else:
            linkedin_pool = list(dict.fromkeys(term for terms in profile_role_lists for term in terms))
            linkedin_skill_pool = list(dict.fromkeys(term for terms in profile_skill_lists for term in terms))
        if not linkedin_pool:
            linkedin_pool = linkedin_skill_pool
        linkedin_pool_size = len(linkedin_pool)
        linkedin_queries = linkedin_pool[:]
        cursor_key = f"linkedin_role_cursor:{priority_user_id}" if priority_user_id is not None else "linkedin_role_cursor:all"
        cursor_row = con.execute("SELECT value FROM app_state WHERE key=?", (cursor_key,)).fetchone()
        try:
            linkedin_cursor = int(cursor_row[0]) if cursor_row else 0
        except (TypeError, ValueError):
            linkedin_cursor = 0
        if linkedin_queries:
            linkedin_cursor %= len(linkedin_queries)
            rotated_linkedin_queries = linkedin_queries[linkedin_cursor:] + linkedin_queries[:linkedin_cursor]
            linkedin_queries = rotated_linkedin_queries[:4]
        source_rows = con.execute("""SELECT * FROM sources
            WHERE url IS NOT NULL AND url != '' AND status != 'Inactivo'
            ORDER BY CASE WHEN lower(name) LIKE '%linkedin%' OR lower(url) LIKE '%linkedin%' THEN 0
                          WHEN lower(url) LIKE '%cfa.org.py/sgi/trabaja-con-nosotros%' THEN 1 ELSE 2 END,
                CASE WHEN last_checked IS NULL THEN 0 ELSE 1 END, last_checked ASC LIMIT 24""").fetchall()
        existing_rows = con.execute("""SELECT id,title,description,source_url,application_url,published_date,
            expiry_date,status,discovery_queries FROM vacancies WHERE status NOT IN ('Cerrada','Vencida')
            ORDER BY CASE WHEN last_verified_at IS NULL THEN 0 ELSE 1 END, last_verified_at ASC LIMIT 2""").fetchall()
        refresh_started = time.monotonic()
        refresh_deadline = refresh_started + 60
        validation_count = 0
        searched = 0
        total_tasks = len(existing_rows) + len(source_rows)
        completed_tasks = 0
        set_refresh_progress(0, total_tasks, "Preparando fuentes y búsquedas recientes")

        def save_aggregate_listing(title, href, context, source_id=None, source_name="Bolsa de empleo"):
            nonlocal discovered
            title = " ".join(repair_mojibake(title or "").split())
            context = repair_mojibake(context or "")
            href = (href or "").strip()
            if not title or not is_aggregate_listing(title, href):
                return False
            combined = fold_text(" ".join((title, context, href)))
            if role_queries and not any(fold_text(term) in combined or role_title_match_score(term, title) >= 28
                                        for term in role_queries):
                return False
            exists = con.execute("SELECT id FROM vacancies WHERE source_url=? OR application_url=?", (href, href)).fetchone()
            if exists:
                con.execute("UPDATE vacancies SET title=?,description=?,last_verified_at=?,status='Nueva' WHERE id=?",
                            (title, context[:1600], now, exists["id"]))
                return False
            company = repair_mojibake(source_name).split(" - ")[0]
            con.execute("""INSERT INTO vacancies
              (title,company,sector,location,modality,description,source_id,source_url,
               application_method,application_url,status,discovered_at,last_verified_at)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (title, company, "Bolsa en conjunto", "Varias localidades", "Varias modalidades",
               (context or "Este portal reúne varias vacantes; revisá cada publicación dentro del sitio.")[:1600],
               source_id, href, "Portal con varias vacantes", href, "Nueva", now, now))
            discovered += 1
            con.commit()
            return True

        def save_listing(title, href, context, source_id=None, source_name="Fuente externa",
                         source_sector="General", verified_listing=None, discovery_query=""):
            nonlocal discovered, new_individual, validation_count
            if time.monotonic() >= refresh_deadline or validation_count >= 35 or new_individual >= 35:
                return False
            title = " ".join(repair_mojibake(title or "").split())
            context = repair_mojibake(context or "")
            href = (href or "").strip()
            if not title or not href.startswith("http") or len(title) < 7:
                return False
            parsed_href = urlparse(href)
            if "linkedin.com" in parsed_href.netloc.lower() and "/jobs/view/" in parsed_href.path.lower():
                href = f"{parsed_href.scheme}://www.linkedin.com{parsed_href.path.rstrip('/')}/"
            if not is_paraguay_vacancy(title, href, context):
                return False
            if is_aggregate_listing(title, href):
                return save_aggregate_listing(title, href, context, source_id, source_name)
            if not is_individual_vacancy(title, href):
                return False
            age_days = reported_listing_age_days(f"{title} {context}", strict=True)
            if age_days is not None and age_days > 28:
                return False
            if not is_relevant_listing(title, context, href, role_queries, skill_queries):
                return False
            linkedin_job_id = None
            if "linkedin.com" in href.lower():
                job_id_match = re.search(r"-(\d{6,})/?$", parsed_href.path)
                linkedin_job_id = job_id_match.group(1) if job_id_match else None
            if linkedin_job_id:
                exists = con.execute("""SELECT id,discovery_queries FROM vacancies
                    WHERE source_url=? OR application_url=? OR source_url LIKE ? OR application_url LIKE ?
                    ORDER BY CASE WHEN source_url=? OR application_url=? THEN 0 ELSE 1 END LIMIT 1""",
                    (href, href, f"%{linkedin_job_id}%", f"%{linkedin_job_id}%", href, href)).fetchone()
            else:
                exists = con.execute("SELECT id,discovery_queries FROM vacancies WHERE source_url=? OR application_url=?", (href, href)).fetchone()
            if exists:
                previous_queries = [x for x in str(exists["discovery_queries"] or "").split("|") if x]
                if discovery_query and discovery_query not in previous_queries:
                    previous_queries.append(discovery_query)
                if verified_listing:
                    con.execute("""UPDATE vacancies SET discovery_queries=?,last_verified_at=?,status='Nueva',
                        published_date=?,location=?,company=?,source_url=?,application_url=? WHERE id=?""",
                        ("|".join(previous_queries) or None, now, verified_listing["published_date"],
                         verified_listing.get("location") or "Paraguay", verified_listing.get("company") or source_name,
                         href, href, exists["id"]))
                elif discovery_query:
                    con.execute("UPDATE vacancies SET discovery_queries=? WHERE id=?",
                                ("|".join(previous_queries), exists["id"]))
                con.commit()
                return False
            try:
                if verified_listing:
                    verified = verified_listing
                else:
                    validation_count += 1
                    verified = validate_listing_page(href, headers, context)
            except Exception:
                return False
            if not verified or verified.get("closed") or not verified["published_date"]:
                return False
            published = parse_public_date(verified["published_date"])
            if not published or published > date.today() or (date.today() - published).days > 28:
                return False
            company = repair_mojibake((verified.get("company") if verified else "") or source_name).split(" - ")[0]
            location = (verified.get("location") if verified else "") or "Paraguay (confirmar ubicación)"
            discovery_queries = discovery_query or None
            con.execute("""INSERT INTO vacancies
              (title,company,sector,location,modality,description,published_date,expiry_date,source_id,
               source_url,application_method,application_url,status,discovered_at,last_verified_at,discovery_queries)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (title, company, source_sector or "General", location, "A confirmar",
               (context or "Descripción no disponible; abrí la publicación original para verificar requisitos y ubicación.")[:1600],
               verified["published_date"], verified["expiry_date"], source_id, href, "Portal", href, "Nueva", now, now,
               discovery_queries))
            discovered += 1
            new_individual += 1
            con.commit()
            return True

        def scan_linkedin_query(search_term, source):
            search_url = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search/?" + urlencode({
                "keywords": search_term, "location": "Paraguay", "f_TPR": "r2419200", "sortBy": "DD", "start": 0
            })
            response = requests.get(search_url, headers={
                **headers, "Accept-Language": "es-PY,es;q=0.9,en;q=0.8"
            }, timeout=(2, 5))
            response.raise_for_status()
            response.encoding = response.apparent_encoding or response.encoding or "utf-8"
            soup = BeautifulSoup(repair_mojibake(response.text), "html.parser")
            for card in soup.select("li"):
                title_node = card.select_one(".base-search-card__title")
                link_node = card.select_one("a.base-card__full-link[href]")
                company_node = card.select_one(".base-search-card__subtitle")
                location_node = card.select_one(".job-search-card__location")
                time_node = card.find("time")
                if not title_node or not link_node or not time_node:
                    continue
                title = " ".join(title_node.get_text(" ", strip=True).split())
                location = " ".join(location_node.get_text(" ", strip=True).split()) if location_node else ""
                company = " ".join(company_node.get_text(" ", strip=True).split()) if company_node else "LinkedIn"
                published = parse_public_date(time_node.get("datetime") or time_node.get_text(" ", strip=True))
                if not published or published > date.today() or (date.today() - published).days > 28:
                    continue
                href = urljoin("https://www.linkedin.com", link_node["href"])
                context = " · ".join(x for x in (company, location,
                    time_node.get_text(" ", strip=True), f"Publicado: {published.isoformat()}") if x)
                live_listing = {"published_date": published.isoformat(), "expiry_date": None,
                                "company": company, "location": location or "Paraguay"}
                save_listing(title, href, context, source["id"], source["name"],
                             source["sector"], live_listing, search_term)
            return True

        def scan_cfa_active_feed(source):
            """Read CFA's public vacancy API; its landing page is a JS shell."""
            endpoint = "https://cfa.org.py/sgi-api/api/vacante/select"
            response = requests.get(endpoint, params={"todas": 1}, headers={
                **headers, "Accept": "application/json", "Origin": "https://cfa.org.py"
            }, timeout=(3, 8))
            response.raise_for_status()
            records = response.json().get("data", [])
            active_ids = set()
            today_date = date.today()
            for record in records:
                expiry = parse_public_date(record.get("fec_fin"))
                # CFA publishes a current vacancies list with an application
                # deadline, but it does not expose a publication date.
                if not expiry or expiry < today_date:
                    continue
                title = " ".join(repair_mojibake(record.get("descripcion") or "").split())
                detail = " ".join(repair_mojibake(record.get("info") or "").split())
                href = record.get("link") or f"https://cfa.org.py/sgi/trabaja-con-nosotros?vacante={record.get('id')}"
                if not title or not is_individual_vacancy(title, href):
                    continue
                active_ids.add(str(record.get("id")))
                canonical_url = f"https://cfa.org.py/sgi/trabaja-con-nosotros?vacante={record.get('id')}"
                exists = con.execute("SELECT id FROM vacancies WHERE source_url=? OR application_url=?",
                                     (canonical_url, canonical_url)).fetchone()
                if exists:
                    con.execute("""UPDATE vacancies SET title=?,description=?,expiry_date=?,last_verified_at=?,
                        status='Nueva',discovery_queries='source-active-feed' WHERE id=?""",
                        (title, detail[:1600], expiry.isoformat(), now, exists["id"]))
                    con.commit()
                    continue
                if not is_relevant_listing(title, detail, href, role_queries, skill_queries):
                    continue
                con.execute("""INSERT INTO vacancies
                      (title,company,sector,location,modality,description,published_date,expiry_date,source_id,
                       source_url,application_method,application_url,status,discovered_at,last_verified_at,discovery_queries)
                      VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (title, "CFA", source["sector"] or "General", "Paraguay (confirmar ubicación)",
                       "A confirmar", detail[:1600], None, expiry.isoformat(), source["id"], canonical_url,
                       "Portal", canonical_url, "Nueva", now, now, "source-active-feed"))
                discovered += 1
                new_individual += 1
                con.commit()
            # A vacancy that disappeared from the official open-vacancy feed is
            # no longer active, even if its detail page still responds.
            tracked = con.execute("SELECT id,source_url,expiry_date FROM vacancies WHERE source_id=? AND discovery_queries='source-active-feed'",
                                  (source["id"],)).fetchall()
            for old in tracked:
                match = re.search(r"vacante=(\d+)", str(old["source_url"] or ""))
                if match and match.group(1) not in active_ids:
                    expiry = parse_public_date(old["expiry_date"])
                    closed_status = "Vencida" if expiry and expiry < today_date else "Cerrada"
                    con.execute("UPDATE vacancies SET status=?,last_verified_at=? WHERE id=?",
                                (closed_status, now, old["id"]))
            con.commit()
            return len(records)

        for vacancy in existing_rows:
            if time.monotonic() >= refresh_deadline or validation_count >= 35:
                break
            published = parse_public_date(vacancy["published_date"])
            expiry = parse_public_date(vacancy["expiry_date"])
            page_url = vacancy["source_url"] or vacancy["application_url"]
            if page_url and "linkedin.com" in urlparse(page_url).netloc.lower():
                # LinkedIn blocks its detail pages for anonymous requests. Its live
                # public search cards below provide the active status and posted date.
                continue
            if "source-active-feed" in str(vacancy.get("discovery_queries") or ""):
                # This row is checked directly against the source's open-vacancy
                # API below; don't probe its JS detail shell as if it held dates.
                continue
            if page_url and is_aggregate_listing(vacancy["title"], page_url):
                try:
                    page_response = requests.get(page_url, headers=headers, timeout=(3, 5))
                    page_status = "Nueva" if page_response.ok else ("Cerrada" if page_response.status_code in (404, 410) else "No verificada")
                except Exception:
                    page_status = None
                if page_status:
                    con.execute("UPDATE vacancies SET status=?,last_verified_at=? WHERE id=?",
                                (page_status, now, vacancy["id"]))
            elif not page_url or not is_individual_vacancy(vacancy["title"], page_url):
                # Unknown/malformed links should not invalidate a prior status;
                # the dashboard applies date and URL filters independently.
                pass
            else:
                try:
                    validation_count += 1
                    page_info = validate_listing_page(page_url, headers,
                        f"{vacancy['title']} {vacancy['description'] or ''}")
                except Exception:
                    page_info = None
                if page_info and page_info.get("closed"):
                    con.execute("UPDATE vacancies SET status='Cerrada',last_verified_at=? WHERE id=?", (now, vacancy["id"]))
                elif not page_info:
                    # Timeouts and bot checks are inconclusive, not proof that a
                    # previously verified vacancy is invalid. Keep its last state.
                    pass
                else:
                    page_published = parse_public_date(page_info["published_date"])
                    resolved_published = page_published if page_published else published
                    resolved_expiry = parse_public_date(page_info["expiry_date"]) or expiry
                    if resolved_expiry and resolved_expiry < date.today():
                        con.execute("UPDATE vacancies SET status='Vencida',last_verified_at=? WHERE id=?", (now, vacancy["id"]))
                    elif resolved_published and (date.today() - resolved_published).days > 28:
                        con.execute("UPDATE vacancies SET published_date=?,status='Vencida',last_verified_at=? WHERE id=?",
                                    (resolved_published.isoformat(), now, vacancy["id"]))
                    elif not resolved_published or resolved_published > date.today():
                        pass
                    else:
                        con.execute("""UPDATE vacancies SET published_date=?,last_verified_at=?,expiry_date=?,
                            status=CASE WHEN status='No verificada' THEN 'Nueva' ELSE status END WHERE id=?""",
                            (resolved_published.isoformat(), now,
                             resolved_expiry.isoformat() if resolved_expiry else None, vacancy["id"]))
            con.commit()
            completed_tasks += 1
            set_refresh_progress(completed_tasks, total_tasks,
                                 f"Verificando vigencia: {vacancy['title'][:55]}")

        for src in source_rows:
            if time.monotonic() >= refresh_deadline:
                break
            try:
                if "linkedin.com" in (src["url"] or "").lower() or "linkedin" in (src["name"] or "").lower():
                    if not linkedin_queries:
                        con.execute("UPDATE sources SET last_checked=?, status='Sin cargos configurados' WHERE id=?", (now, src["id"]))
                        con.commit()
                        continue
                    query_successes = 0
                    query_failures = 0
                    query_attempted = 0
                    for search_term in linkedin_queries:
                        if time.monotonic() >= refresh_deadline or new_individual >= 35:
                            break
                        query_attempted += 1
                        try:
                            query_successes += bool(scan_linkedin_query(search_term, src))
                        except Exception:
                            query_failures += 1
                            app.logger.info("LinkedIn no respondió para el cargo del perfil: %s", search_term)
                    if query_successes:
                        next_cursor = (linkedin_cursor + query_attempted) % max(1, linkedin_pool_size)
                        con.execute("INSERT INTO app_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                    (cursor_key, str(next_cursor)))
                        status = "Consultado con cargos del perfil" if not query_failures else "Consultado parcialmente con cargos del perfil"
                        con.execute("UPDATE sources SET last_checked=?, status=? WHERE id=?", (now, status, src["id"]))
                        checked += 1
                    else:
                        con.execute("UPDATE sources SET last_checked=?, status='Revisión manual requerida' WHERE id=?", (now, src["id"]))
                        failures.append(src["name"])
                    con.commit()
                    completed_tasks += 1
                    set_refresh_progress(completed_tasks, total_tasks, f"LinkedIn: búsqueda dinámica para {len(linkedin_queries)} cargos")
                    continue

                if "cfa.org.py/sgi/trabaja-con-nosotros" in (src["url"] or "").lower():
                    scan_cfa_active_feed(src)
                    con.execute("UPDATE sources SET last_checked=?, status='Consultado desde listado oficial de vacantes' WHERE id=?", (now, src["id"]))
                    checked += 1
                    con.commit()
                    completed_tasks += 1
                    set_refresh_progress(completed_tasks, total_tasks, "CFA: vacantes activas consultadas")
                    continue

                response = requests.get(src["url"], headers=headers, timeout=(3, 5))
                response.raise_for_status()
                response.encoding = response.apparent_encoding or response.encoding or "utf-8"
                soup = BeautifulSoup(repair_mojibake(response.text), "html.parser")
                anchors = soup.find_all("a", href=True)
                for a in anchors[:80]:
                    title = " ".join(a.get_text(" ", strip=True).split())
                    href = urljoin(src["url"], a["href"])
                    parent = a
                    for _ in range(2):
                        nxt = getattr(parent, "parent", None)
                        if nxt is None or getattr(nxt, "name", "") in ("body", "html", "main"):
                            break
                        if hasattr(nxt, "find_all") and len(nxt.find_all("a", href=True)) > 3:
                            break
                        parent = nxt
                    context = parent.get_text(" ", strip=True)[:1600] if hasattr(parent, "get_text") else title
                    save_listing(title, href, context, src["id"], src["name"], src["sector"])
                con.execute("UPDATE sources SET last_checked=?, status='Consultado' WHERE id=?", (now, src["id"]))
                checked += 1
            except Exception:
                con.execute("UPDATE sources SET last_checked=?, status='Revisión manual requerida' WHERE id=?", (now, src["id"]))
                failures.append(src["name"])
            con.commit()
            completed_tasks += 1
            set_refresh_progress(completed_tasks, total_tasks, f"Fuente consultada: {src['name']}")

    set_refresh_progress(total_tasks, total_tasks, "Búsqueda completada")
    return {"checked": checked, "searched": searched, "discovered": discovered,
            "new_individual": new_individual, "failures": len(failures)}

def get_refresh_state():
    with db() as con:
        rows = con.execute("SELECT key,value FROM app_state WHERE key IN ('last_refresh','last_refresh_summary')").fetchall()
    state = {row["key"]: row["value"] for row in rows}
    return state.get("last_refresh"), state.get("last_refresh_summary", "")

def user_refresh_due(user_id):
    """Refresh once per account so a startup scan cannot use another profile."""
    if user_id is None:
        return False
    key = f"last_profile_refresh:{user_id}"
    with db() as con:
        row = con.execute("SELECT value FROM app_state WHERE key=?", (key,)).fetchone()
    if not row or not row[0]:
        return True
    try:
        previous = datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S")
        return datetime.now() - previous >= timedelta(minutes=refresh_interval_minutes)
    except ValueError:
        return True

def get_latest_individual_new_count():
    with db() as con:
        row = con.execute("SELECT value FROM app_state WHERE key='last_individual_new'").fetchone()
    try:
        return max(0, int(row[0])) if row else 0
    except (TypeError, ValueError):
        return 0

def save_refresh_state(summary, new_individual=None):
    completed = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with db() as con:
        updates = [("last_refresh", completed), ("last_refresh_summary", summary)]
        if new_individual is not None:
            updates.append(("last_individual_new", str(max(0, int(new_individual)))))
        con.executemany("INSERT INTO app_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", updates)
    return completed

def refresh_due(last_refresh):
    if listing_validation_required:
        return True
    if not last_refresh:
        return True
    try:
        previous = datetime.strptime(last_refresh, "%Y-%m-%d %H:%M:%S")
        return datetime.now() - previous >= timedelta(minutes=refresh_interval_minutes)
    except ValueError:
        return True

def has_active_search_preferences(user_id=None):
    """Return True only when the target user (or any user if None) has job_titles or keywords configured."""
    with db() as con:
        if user_id is not None:
            row = con.execute(
                "SELECT job_titles, keywords FROM user_preferences WHERE user_id=?",
                (user_id,),
            ).fetchone()
            return bool(row and ((row["job_titles"] or "").strip() or (row["keywords"] or "").strip()))
        row = con.execute(
            "SELECT 1 FROM user_preferences WHERE trim(coalesce(job_titles,''))!='' OR trim(coalesce(keywords,''))!='' LIMIT 1"
        ).fetchone()
        return bool(row)

def start_background_refresh(priority_user_id=None):
    global refresh_progress, listing_validation_required
    if not has_active_search_preferences(priority_user_id):
        return False
    if not refresh_lock.acquire(blocking=False):
        return False
    refresh_progress = {"done": 0, "total": 0, "percent": 0, "message": "Preparando la búsqueda"}
    def worker():
        global listing_validation_required
        try:
            result = perform_source_refresh(priority_user_id)
            summary = (f"{result['checked']} portales cargados consultados, "
                       f"{result['new_individual']} vacantes individuales nuevas y {result['failures']} fuentes para revisar.")
            save_refresh_state(summary, result["new_individual"])
            with db() as con:
                con.execute("INSERT INTO app_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            ("listing_validation_version", "3"))
                if priority_user_id is not None:
                    con.execute("INSERT INTO app_state(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (f"last_profile_refresh:{priority_user_id}", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            listing_validation_required = False
            set_refresh_progress(refresh_progress.get("total", 1), refresh_progress.get("total", 1), "Búsqueda completada")
        except Exception:
            app.logger.exception("Falló la actualización automática de vacantes")
            try:
                save_refresh_state("La actualización falló. Revisá la consola de la aplicación.", 0)
                set_refresh_progress(1, 1, "La búsqueda falló; revisá la consola")
            except Exception:
                app.logger.exception("No se pudo guardar el estado de actualización")
        finally:
            refresh_lock.release()
    Thread(target=worker, name="jobfinder-refresh", daemon=True).start()
    return True

def start_refresh_scheduler():
    def scheduler():
        while not refresh_scheduler_stop.wait(60):
            try:
                last_refresh, _ = get_refresh_state()
                if refresh_due(last_refresh):
                    start_background_refresh()
            except Exception:
                app.logger.exception("Error al comprobar el intervalo de actualización")
    Thread(target=scheduler, name="jobfinder-refresh-scheduler", daemon=True).start()

@app.route("/refresh", methods=["POST"])
@login_required
def refresh_sources():
    if not has_active_search_preferences(session.get("user_id")):
        flash("Primero subí tu CV o configurá al menos un cargo o habilidad en Preferencias para buscar vacantes.")
        return redirect(url_for("dashboard", view="aggregate") if request.form.get("view") == "aggregate" else url_for("dashboard"))
    started = start_background_refresh(session.get("user_id"))
    if started:
        flash("La búsqueda manual comenzó. Podés seguir el avance en el botón Actualizar.")
    else:
        flash("La búsqueda ya está en curso.")
    return redirect(url_for("dashboard", view="aggregate") if request.form.get("view") == "aggregate" else url_for("dashboard"))

@app.route("/refresh/auto", methods=["POST"])
@login_required
def refresh_auto():
    last_refresh, _ = get_refresh_state()
    started = False
    if has_active_search_preferences(session.get("user_id")) and (refresh_due(last_refresh) or user_refresh_due(session.get("user_id"))):
        started = start_background_refresh(session.get("user_id"))
    return jsonify({"started": started, "running": refresh_lock.locked(), "last_refresh": last_refresh})

@app.route("/refresh/status")
@login_required
def refresh_status():
    last_refresh, summary = get_refresh_state()
    return jsonify({"running": refresh_lock.locked(), "last_refresh": last_refresh,
                    "summary": summary, "new_individual": get_latest_individual_new_count(),
                    "progress": dict(refresh_progress)})


@app.route("/discover-sources", methods=["GET","POST"])
@login_required
def discover_sources():
    if request.method == "GET":
        return redirect(url_for("sources", discover="1"))
    if request.method=="POST":
        query=request.form.get("query","").strip() or "Paraguay empresas trabaja con nosotros bolsa empleo"
        sector=request.form.get("sector","Empresas paraguayas")
        found=0
        skipped=0
        try:
            # DuckDuckGo HTML search for candidate official career pages; candidates are never auto-trusted.
            resp=requests.post("https://html.duckduckgo.com/html/",data={"q":query+" Paraguay trabaja con nosotros empleo carreras"},
                               headers={"User-Agent":"Mozilla/5.0 JobFinderPY/1.0"},timeout=18)
            resp.raise_for_status()
            soup=BeautifulSoup(resp.text,"html.parser")
            with db() as con:
                for a in soup.select("a.result__a"):
                    name=" ".join(a.get_text(" ",strip=True).split())
                    url=a.get("href","")
                    if not url.startswith("http") or any(x in url for x in ("duckduckgo.com","linkedin.com","facebook.com","instagram.com")):
                        continue
                    if len(name)<4: continue
                    if find_duplicate_source(con, name, url):
                        skipped += 1
                        continue
                    duplicate_candidate = any(
                        canonical_source_url(candidate["url"]) == canonical_source_url(url) or
                        canonical_source_name(candidate["name"]) == canonical_source_name(name)
                        for candidate in con.execute("SELECT name,url FROM source_candidates").fetchall()
                    )
                    if duplicate_candidate:
                        skipped += 1
                        continue
                    try:
                        con.execute("INSERT OR IGNORE INTO source_candidates(name,url,sector,discovery_query) VALUES(?,?,?,?)",
                                    (name,url,sector,query))
                        found += con.execute("SELECT changes()").fetchone()[0]
                    except sqlite3.Error:
                        pass
            flash(f"Búsqueda lista: {found} portales nuevos para revisar; {skipped} duplicados omitidos.")
        except Exception:
            flash("No se pudo consultar el buscador ahora. Intentá nuevamente desde Fuentes de empleo.")
        return redirect(url_for("sources", discover="1"))

@app.route("/discover-sources/<int:cid>/approve", methods=["POST"])
@login_required
def approve_source_candidate(cid):
    was_duplicate = False
    with db() as con:
        c=con.execute("SELECT * FROM source_candidates WHERE id=?",(cid,)).fetchone()
        if c:
            duplicate = find_duplicate_source(con, c["name"], c["url"])
            if duplicate:
                was_duplicate = True
                con.execute("UPDATE source_candidates SET status='Duplicado de una fuente existente' WHERE id=?",(cid,))
            else:
                con.execute("""INSERT INTO sources(name,sector,source_type,url,method,frequency,status,notes)
                    VALUES(?,?,?,?,?,?,?,?)""",(c["name"],c["sector"],"Portal por verificar",c["url"],
                    "Revisión manual","Diaria","Pendiente de verificación","Candidato encontrado automáticamente; confirmar que sea sitio oficial y tenga sección de carreras."))
                con.execute("UPDATE source_candidates SET status='Agregado para verificación' WHERE id=?",(cid,))
    flash("Ese portal ya existe en Fuentes de empleo; lo marqué como duplicado." if was_duplicate else "Fuente agregada como pendiente de verificación.")
    return redirect(url_for("sources", discover="1"))

PARAGUAY_DEFAULT_PORTALS = [
    ("Bolsa de Trabajo Paraguay", "General", "Bolsa de empleo", "https://www.bolsadetrabajo.com.py/", "Portal público", "Diaria", "Activo", "Bolsa de empleo nacional de Paraguay"),
    ("EmpleaPy (MTESS)", "General", "Bolsa de empleo", "https://emplea.mtess.gov.py/", "Portal público", "Diaria", "Activo", "Portal oficial del Ministerio de Trabajo, Empleo y Seguridad Social"),
    ("BuscoJobs Paraguay", "General", "Bolsa de empleo", "https://www.buscojobs.com.py/", "Portal público", "Diaria", "Activo", "Bolsa de empleo con vacantes en todo Paraguay"),
    ("Computrabajo Paraguay", "General", "Bolsa de empleo", "https://py.computrabajo.com/", "Portal público", "Diaria", "Activo", "Portal de vacantes laborales en Paraguay"),
    ("Pivot Paraguay", "General", "Bolsa de empleo", "https://www.pivot.com.py/", "Portal público", "Diaria", "Activo", "Portal paraguayo de oportunidades laborales"),
    ("Indeed Paraguay", "General", "Agregador", "https://py.indeed.com/", "Portal público", "Diaria", "Activo", "Agregador de empleos en Paraguay"),
    ("LinkedIn Jobs - Paraguay", "General", "Agregador", "https://py.linkedin.com/jobs/search/?location=Paraguay", "Consulta pública / revisión", "Diaria", "Activo", "Búsqueda dinámica en LinkedIn para Paraguay"),
    ("ManpowerGroup Paraguay", "General", "Consultora", "https://www.manpowergroup.com.py/", "Portal público", "Diaria", "Activo", "Consultora de talento y búsquedas en Paraguay"),
    ("Jobs Paraguay", "General", "Consultora", "https://www.jobs.com.py/", "Portal público", "Diaria", "Activo", "Consultora de RRHH y selección en Paraguay"),
    ("Opcionempleo Paraguay", "General", "Agregador", "https://www.opcionempleo.com.py/", "Portal público", "Diaria", "Activo", "Buscador de empleos en Paraguay"),
    ("Jooble Paraguay", "General", "Agregador", "https://py.jooble.org/", "Portal público", "Diaria", "Activo", "Agregador de vacantes en Paraguay"),
]

@app.route("/sources/add-paraguay", methods=["POST"])
@login_required
def add_paraguay_sources():
    added = 0
    skipped = 0
    with db() as con:
        for row in PARAGUAY_DEFAULT_PORTALS:
            if find_duplicate_source(con, row[0], row[3]):
                skipped += 1
            else:
                con.execute(
                    "INSERT INTO sources(name,sector,source_type,url,method,frequency,status,notes) VALUES(?,?,?,?,?,?,?,?)",
                    row,
                )
                added += 1
    if added:
        start_background_refresh(session.get("user_id"))
        flash(f"Se agregaron {added} portales de Paraguay automáticamente ({skipped} ya estaban en tu base).")
    else:
        flash(f"Tu base ya incluye los {skipped} portales principales de Paraguay.")
    return redirect(url_for("sources"))

@app.route("/sources", methods=["GET", "POST"])
@login_required
def sources():
    if request.method == "POST":
        d = request.form
        with db() as con:
            duplicate = find_duplicate_source(con, d.get("name"), d.get("url"))
            if not duplicate:
                con.execute("INSERT INTO sources(name,sector,source_type,url,method,frequency,status,notes) VALUES(?,?,?,?,?,?,?,?)",
                            (d.get("name"), d.get("sector"), d.get("source_type"), d.get("url"), d.get("method"),
                             d.get("frequency"), d.get("status"), d.get("notes")))
        flash("Esa fuente ya existe; no agregué un duplicado." if duplicate else "Fuente guardada.")
        return redirect(url_for("sources"))
    with db() as con:
        rows = con.execute("SELECT * FROM sources ORDER BY name").fetchall()
        candidates = con.execute("SELECT * FROM source_candidates ORDER BY discovered_at DESC LIMIT 50").fetchall()
    return render_template("sources.html", sources=rows, candidates=candidates,
                           open_discover=request.args.get("discover") == "1")


@app.route("/applications")
@login_required
def applications():
    with db() as con:
        rows = con.execute("""SELECT a.*, v.title, v.company, v.application_method, v.email,
                            v.application_url, v.source_url
                            FROM applications a JOIN vacancies v ON v.id=a.vacancy_id
                            WHERE a.user_id=? AND a.status NOT IN ('Para postular','No me interesa','Cerrada','Vencida')
                            ORDER BY a.applied_at DESC""", (session["user_id"],)).fetchall()
    return render_template("applications.html", applications=rows)

APPLICATION_STATUSES = (
    "Preparando postulación", "Para postular", "Postulado", "Entrevista", "Prueba técnica",
    "No me contactaron", "No me interesa", "Seleccionado", "Rechazado", "Cancelado", "Cerrada", "Vencida"
)

@app.route("/applications/<int:aid>/status", methods=["POST"])
@login_required
def application_status(aid):
    status = request.form.get("status", "Postulado")
    if status not in APPLICATION_STATUSES:
        flash("Ese estado no es válido.")
        return redirect(url_for("applications"))
    with db() as con:
        con.execute("UPDATE applications SET status=? WHERE id=? AND user_id=?", (status, aid, session["user_id"]))
    flash("Historial actualizado.")
    return redirect(url_for("applications"))


@app.route("/vacancies/new", methods=["GET", "POST"])
@login_required
def new_vacancy():
    flash("Las vacantes se actualizan automáticamente según tus preferencias de búsqueda.")
    return redirect(url_for("dashboard"))


@app.route("/vacancies/<int:vid>/apply", methods=["POST"])
@login_required
def apply_vacancy(vid):
    with db() as con:
        v = con.execute("SELECT * FROM vacancies WHERE id=?", (vid,)).fetchone()
        if not v:
            flash("No se encontró la vacante.")
            return redirect(url_for("dashboard"))
        exists = con.execute("SELECT id,status FROM applications WHERE vacancy_id=? AND user_id=? ORDER BY id DESC LIMIT 1", (vid, session["user_id"])).fetchone()
        if not exists:
            con.execute("INSERT INTO applications(vacancy_id,status,notes,user_id) VALUES(?,?,?,?)", (vid, "Preparando postulación", "Registrado desde el panel de vacantes", session["user_id"]))
        elif exists["status"] in ("Para postular", "No me interesa", "Cancelado"):
            con.execute("UPDATE applications SET status=?,notes=? WHERE id=? AND user_id=?",
                        ("Preparando postulación", "Registrado desde el panel de vacantes", exists["id"], session["user_id"]))
        if v["email"]:
            subject = v["email_subject"] or f"Postulación – {v['title']}"
            body = f"Hola,\\n\\nMe gustaría postularme al cargo de {v['title']}. Adjunto mi currículum para su consideración.\\n\\nSaludos cordiales."
            target = f"mailto:{v['email']}?subject={quote(subject)}&body={quote(body)}"
        else:
            target = v["application_url"] or v["source_url"]
    if target:
        return redirect(target)
    flash("Esta oferta no tiene correo ni enlace de postulación registrado. Revisá el enlace de la publicación.")
    return redirect(url_for("applications"))


@app.route("/vacancies/<int:vid>/status", methods=["POST"])
@login_required
def update_status(vid):
    status = request.form.get("status", "Para postular")
    if status not in APPLICATION_STATUSES:
        flash("Ese estado no es válido.")
        return redirect(url_for("dashboard"))
    with db() as con:
        row = con.execute("SELECT id FROM applications WHERE vacancy_id=? AND user_id=? ORDER BY id DESC LIMIT 1",
                          (vid, session["user_id"])).fetchone()
        if row:
            con.execute("UPDATE applications SET status=? WHERE id=? AND user_id=?",
                        (status, row["id"], session["user_id"]))
        else:
            con.execute("INSERT INTO applications(vacancy_id,status,user_id) VALUES(?,?,?)",
                        (vid, status, session["user_id"]))
    flash("Tu seguimiento personal fue actualizado.")
    return redirect(url_for("dashboard"))


@app.route("/vacancies/<int:vid>/delete", methods=["POST"])
@login_required
def delete_vacancy(vid):
    with db() as con:
        con.execute("DELETE FROM vacancies WHERE id=?", (vid,))
    flash("Vacante eliminada.")
    return redirect(url_for("dashboard"))


@app.route("/about")
@login_required
def about():
    return render_template("about.html")


# ============================================================================
# JSON API for the Next.js shadcn/ui Frontend (http://127.0.0.1:3000)
# ============================================================================
def _api_auth_error():
    if not session.get("user_id") or session.get("boot_id") != SERVER_BOOT_ID:
        session.clear()
        return jsonify({"ok": False, "error": "Sesión no iniciada", "authenticated": False}), 401
    return None

@app.route("/api/me")
def api_me():
    if not session.get("user_id") or session.get("boot_id") != SERVER_BOOT_ID:
        session.clear()
        return jsonify({"authenticated": False, "user": None, "boot_id": SERVER_BOOT_ID})
    ollama_model = local_ollama_model()
    return jsonify({
        "authenticated": True,
        "boot_id": SERVER_BOOT_ID,
        "user": {"id": session["user_id"], "username": session.get("username", "Usuario")},
        "ai_available": bool(ollama_model or os.environ.get("OPENAI_API_KEY", "").strip()),
        "ai_provider": f"Llama local ({ollama_model})" if ollama_model else ("OpenAI" if os.environ.get("OPENAI_API_KEY", "").strip() else "Local"),
    })

@app.route("/api/profiles", methods=["GET"])
def api_profiles():
    if request.args.get("fresh") == "1":
        session.clear()
    with db() as con:
        users = [dict(r) for r in con.execute("SELECT id, username FROM users ORDER BY lower(username), id").fetchall()]
    return jsonify({"ok": True, "users": users, "boot_id": SERVER_BOOT_ID})

@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or request.form
    try:
        profile_id = int(data.get("profile_id", 0))
    except (TypeError, ValueError):
        profile_id = 0
    with db() as con:
        user = con.execute("SELECT id, username FROM users WHERE id=?", (profile_id,)).fetchone()
    if not user:
        return jsonify({"ok": False, "error": "Perfil no encontrado."}), 404
    session.clear()
    session["user_id"] = user["id"]
    session["username"] = user["username"]
    session["boot_id"] = SERVER_BOOT_ID
    return jsonify({"ok": True, "user": {"id": user["id"], "username": user["username"]}})

@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json(silent=True) or request.form
    username = re.sub(r"\s+", " ", str(data.get("username", ""))).strip()
    if len(username) < 2 or len(username) > 40:
        return jsonify({"ok": False, "error": "Ingresá un nombre de entre 2 y 40 caracteres."}), 400
    try:
        with db() as con:
            if con.execute("SELECT id FROM users WHERE lower(username)=lower(?)", (username,)).fetchone():
                return jsonify({"ok": False, "error": "Ya existe un perfil con ese nombre."}), 409
            email = f"local-{uuid.uuid4().hex}@jobfinder.invalid"
            salt, digest = hash_password(secrets.token_urlsafe(48))
            cur = con.execute("INSERT INTO users(username,email,password_salt,password_hash) VALUES(?,?,?,?)", (username, email, salt, digest))
            con.execute("INSERT INTO user_preferences(user_id,job_titles,keywords,sectors,location,modality,remote_allowed) VALUES(?,?,?,?,?,?,?)",
                        (cur.lastrowid, "", "", "", "Paraguay", "", 0))
            uid = cur.lastrowid
        session.clear()
        session["user_id"] = uid
        session["username"] = username
        session["boot_id"] = SERVER_BOOT_ID
        return jsonify({"ok": True, "user": {"id": uid, "username": username}})
    except sqlite3.IntegrityError:
        return jsonify({"ok": False, "error": "No se pudo crear ese perfil."}), 409

@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})

@app.route("/api/profiles/delete", methods=["POST"])
def api_delete_profile():
    data = request.get_json(silent=True) or request.form
    try:
        profile_id = int(data.get("profile_id", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "ID inválido."}), 400
    stored_name = None
    with db() as con:
        user = con.execute("SELECT id, username FROM users WHERE id=?", (profile_id,)).fetchone()
        if not user:
            return jsonify({"ok": False, "error": "Perfil no encontrado."}), 404
        cv = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?", (profile_id,)).fetchone()
        stored_name = cv["stored_name"] if cv else None
        con.execute("DELETE FROM applications WHERE user_id=?", (profile_id,))
        con.execute("DELETE FROM users WHERE id=?", (profile_id,))
        con.execute("DELETE FROM app_state WHERE key IN (?,?)",
                    (f"last_profile_refresh:{profile_id}", f"linkedin_role_cursor:{profile_id}"))
    if stored_name:
        cv_path = PRIVATE_UPLOAD_DIR / Path(stored_name).name
        if cv_path.is_file():
            cv_path.unlink()
    if session.get("user_id") == profile_id:
        session.clear()
    return jsonify({"ok": True, "deleted": user["username"]})

@app.route("/api/dashboard", methods=["GET"])
def api_dashboard():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    q = request.args.get("q", "").strip()
    view_mode = "aggregate" if request.args.get("view") == "aggregate" else "individual"
    sector = request.args.get("sector", "").strip()
    modality = request.args.get("modality", "").strip()
    city = request.args.get("city", "").strip()
    sort_by = request.args.get("sort", "match")
    recency = request.args.get("recency", "28days")
    today = date.today()

    last_refresh, refresh_summary = get_refresh_state()
    latest_new = get_latest_individual_new_count()
    ollama_model = local_ollama_model()
    ai_available = bool(ollama_model or os.environ.get("OPENAI_API_KEY", "").strip())

    with db() as con:
        pref = sync_cv_search_profile(con, uid)
        has_search_profile = bool(pref and any((pref[f] or "").strip() for f in ("job_titles", "keywords")))
        preferred_modalities = normalize_modalities(pref["modality"] if pref else "")
        latest_ats = con.execute("SELECT id, original_name, score, scanned_at FROM cv_ats_history WHERE user_id=? ORDER BY id DESC LIMIT 1", (uid,)).fetchone()
        has_cv = bool(con.execute("SELECT 1 FROM user_cvs WHERE user_id=?", (uid,)).fetchone())

        if has_search_profile and (refresh_due(last_refresh) or user_refresh_due(uid)):
            start_background_refresh(uid)

        sql = """SELECT v.*, s.name AS source_name,
                 (SELECT a.status FROM applications a WHERE a.vacancy_id=v.id AND a.user_id=? ORDER BY a.id DESC LIMIT 1) AS personal_status
                 FROM vacancies v LEFT JOIN sources s ON s.id=v.source_id
                 WHERE v.source_id IS NOT NULL"""
        args = [uid]
        if sector:
            sql += " AND v.sector=?"
            args.append(sector)
        sql += " ORDER BY CASE WHEN v.published_date IS NOT NULL AND v.published_date != '' THEN 0 ELSE 1 END, v.published_date DESC, v.discovered_at DESC, v.id DESC"
        all_rows = [dict(r) for r in con.execute(sql, args).fetchall()]
        all_rows = [v for v in all_rows if is_paraguay_vacancy(v["title"], v["source_url"] or v["application_url"], v["description"], v["location"])]

        city_options = sorted({
            str(r["location"]).split(",")[0].strip() for r in all_rows
            if r.get("location") and str(r["location"]).split(",")[0].strip().casefold() not in ("paraguay", "paraguay (confirmar ubicación)", "varias localidades")
        })
        sector_options = sorted({
            str(r["sector"]).strip() for r in all_rows
            if r.get("sector") and str(r["sector"]).strip() != "Bolsa en conjunto"
        } | {s.strip() for s in ((pref["sectors"] if pref else "") or "").split(",") if s.strip()})

        if view_mode == "aggregate":
            vacancies = [v for v in all_rows if (v["status"] or "Nueva") not in ("Cerrada", "Vencida") and is_aggregate_listing(v["title"], v["source_url"] or v["application_url"])]
        else:
            vacancies = [v for v in all_rows if (v["status"] or "Nueva") not in ("Cerrada", "Vencida", "No verificada") and is_individual_vacancy(v["title"], v["source_url"] or v["application_url"]) and v["personal_status"] in (None, "Para postular")]

        has_explicit = bool(q or sector or city or modality)
        if not has_search_profile and not has_explicit:
            vacancies = []

        if q:
            tokens = [fold_text(p) for p in q.split() if p]
            vacancies = [v for v in vacancies if all(tok in fold_text(" ".join(str(v.get(k) or "") for k in ("title", "company", "description", "sector", "location"))) for tok in tokens)]
        if city:
            c_norm = fold_text(city)
            vacancies = [v for v in vacancies if c_norm in fold_text(v.get("location") or "")]
        if modality:
            m_norm = fold_text(modality)
            stem = "remot" if m_norm.startswith("remot") else ("hibrid" if m_norm.startswith("hibrid") else m_norm)
            vacancies = [v for v in vacancies if stem in fold_text(f"{v.get('modality') or ''} {v.get('title') or ''}")]

        recency_days = {"7days": 7, "14days": 14, "28days": 28}.get(recency, 28)
        cutoff = today - timedelta(days=recency_days - 1)
        if view_mode == "individual":
            def _recent(v):
                pub = parse_public_date(v.get("published_date"))
                if pub:
                    return cutoff <= pub <= today
                disc = parse_public_date(str(v.get("discovered_at") or "")[:10])
                if disc:
                    return cutoff <= disc <= today
                return True
            vacancies = [v for v in vacancies if _recent(v)]

        profile_terms = []
        if pref:
            for field in ("job_titles", "keywords"):
                profile_terms.extend([x.strip().lower() for x in (pref[field] or "").split(",") if x.strip()])
        requested_roles = [r.strip() for r in ((pref["job_titles"] if pref else "") or "").split(",") if r.strip()]

        enriched = []
        for v in vacancies:
            haystack = fold_text(" ".join(str(v.get(k) or "") for k in ("title", "description", "sector", "company")))
            hits = [t for t in set(profile_terms) if _term_in_text(t, haystack)]
            kw_score = round(100 * len(hits) / max(1, len(set(profile_terms)))) if profile_terms else 0
            role_score = max((role_title_match_score(role, fold_text(v.get("title") or "")) for role in requested_roles), default=0)
            score = min(100, round(role_score * 0.75 + kw_score * 0.25) if role_score else kw_score)
            v["profile_score"] = score
            v["matched_terms"] = hits[:6]
            enriched.append(v)

        if sort_by == "recent":
            enriched.sort(key=lambda x: (x.get("published_date") or "", x.get("discovered_at") or ""), reverse=True)
        else:
            enriched.sort(key=lambda x: (x.get("profile_score", 0), x.get("published_date") or ""), reverse=True)

        active_apps = con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND status NOT IN ('Para postular','No me interesa','Cerrada','Vencida','Rechazado','Cancelado')", (uid,)).fetchone()[0]
        in_review = con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND status IN ('Postulado','Prueba técnica','Preparando postulación')", (uid,)).fetchone()[0]
        interviews = con.execute("SELECT COUNT(*) FROM applications WHERE user_id=? AND status IN ('Entrevista','Seleccionado')", (uid,)).fetchone()[0]
        recent_apps = [dict(r) for r in con.execute("SELECT a.id, a.status, a.applied_at, v.title, v.company FROM applications a JOIN vacancies v ON v.id=a.vacancy_id WHERE a.user_id=? ORDER BY a.id DESC LIMIT 5", (uid,)).fetchall()]
        sources_count = con.execute("SELECT COUNT(*) FROM sources").fetchone()[0]

    return jsonify({
        "ok": True,
        "has_cv": has_cv,
        "has_search_profile": has_search_profile,
        "latest_ats": dict(latest_ats) if latest_ats else None,
        "stats": {
            "active_applications": active_apps,
            "in_review": in_review,
            "interviews": interviews,
            "vacancies_found": len(enriched),
            "sources_count": sources_count,
        },
        "vacancies": enriched[:60],
        "recent_applications": recent_apps,
        "city_options": city_options,
        "sector_options": sector_options,
        "preferences": dict(pref) if pref else {},
        "selected_modalities": preferred_modalities,
        "refresh": {
            "running": refresh_lock.locked(),
            "last_refresh": last_refresh,
            "summary": refresh_summary,
            "new_count": latest_new,
            "progress": dict(refresh_progress),
        },
        "ai": {
            "available": ai_available,
            "provider": f"Llama local ({ollama_model})" if ollama_model else ("OpenAI" if os.environ.get("OPENAI_API_KEY", "").strip() else "Local"),
        },
    })

@app.route("/api/cv", methods=["GET"])
def api_cv_get():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    scan_id = request.args.get("scan", type=int)
    with db() as con:
        cv = con.execute("SELECT original_name, stored_name, skills, uploaded_at, extracted_text FROM user_cvs WHERE user_id=?", (uid,)).fetchone()
        history = [dict(r) for r in con.execute("SELECT id, original_name, score, scanned_at FROM cv_ats_history WHERE user_id=? ORDER BY id DESC LIMIT 20", (uid,)).fetchall()]
        selected = None
        if scan_id:
            selected = con.execute("SELECT id, report_json, original_name, scanned_at FROM cv_ats_history WHERE user_id=? AND id=?", (uid, scan_id)).fetchone()
        elif history:
            selected = con.execute("SELECT id, report_json, original_name, scanned_at FROM cv_ats_history WHERE user_id=? AND id=?", (uid, history[0]["id"])).fetchone()
    cv_profile = build_cv_profile(cv["extracted_text"]) if cv else None
    cv_display_text = split_cv_layout_columns(cv["extracted_text"])[:6000] if cv else ""
    ats_report = json.loads(selected["report_json"]) if selected else None
    ollama_model = local_ollama_model()
    return jsonify({
        "ok": True,
        "cv": {"original_name": cv["original_name"], "uploaded_at": cv["uploaded_at"], "display_text": cv_display_text} if cv else None,
        "profile": cv_profile,
        "ats_report": ats_report,
        "ats_source_name": selected["original_name"] if selected else (cv["original_name"] if cv else None),
        "history": history,
        "ai_available": bool(ollama_model or os.environ.get("OPENAI_API_KEY", "").strip()),
        "ai_provider": f"Llama local ({ollama_model})" if ollama_model else ("OpenAI" if os.environ.get("OPENAI_API_KEY", "").strip() else "Local"),
    })

@app.route("/api/cv/upload", methods=["POST"])
def api_cv_upload():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    upload = request.files.get("cv_file")
    if not upload or not upload.filename:
        return jsonify({"ok": False, "error": "Seleccioná un archivo PDF, DOCX o TXT."}), 400
    original = secure_filename(upload.filename)
    ext = Path(original).suffix.lower()
    if ext not in CV_ALLOWED_EXTENSIONS:
        return jsonify({"ok": False, "error": "Formato no admitido. Subí PDF, DOCX o TXT."}), 400
    stored = f"{uid}_{uuid.uuid4().hex}{ext}"
    destination = PRIVATE_UPLOAD_DIR / stored
    upload.save(destination)
    try:
        extracted = extract_cv_text(destination, ext)
        if len(extracted.strip()) < 30:
            raise ValueError("No se pudo extraer texto legible. Si tu PDF es escaneado como imagen, usá un PDF con texto seleccionable.")
        skills = detect_cv_skills(extracted)
        profile = build_cv_profile(extracted, skills)
        profile, ai_notice = enhance_cv_profile_with_ai(extracted, profile)
        # Clean dates from AI/parser output before saving
        clean_roles = clean_profile_list(", ".join(profile.get("roles") or []))
        clean_keywords = clean_profile_list(", ".join(profile.get("keywords") or []))
        clean_sectors = clean_profile_list(", ".join(profile.get("sectors") or []))
        ats_report = analyze_cv_ats(extracted)
        with db() as con:
            previous = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?", (uid,)).fetchone()
            con.execute("""INSERT INTO user_cvs(user_id,original_name,stored_name,extracted_text,skills,uploaded_at)
                VALUES(?,?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET original_name=excluded.original_name,
                stored_name=excluded.stored_name, extracted_text=excluded.extracted_text,
                skills=excluded.skills, uploaded_at=CURRENT_TIMESTAMP""",
                (uid, original, stored, extracted, clean_keywords))
            con.execute("""INSERT INTO user_preferences(user_id,job_titles,keywords,sectors,location,modality,remote_allowed,cv_profile_hash)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    job_titles=excluded.job_titles, keywords=excluded.keywords,
                    sectors=excluded.sectors, cv_profile_hash=excluded.cv_profile_hash""",
                (uid, clean_roles, clean_keywords, clean_sectors, "Paraguay", "", 0, cv_text_fingerprint(extracted)))
            cur = con.execute("INSERT INTO cv_ats_history(user_id,original_name,score,report_json) VALUES(?,?,?,?)",
                              (uid, original, ats_report["score"], json.dumps(ats_report, ensure_ascii=False)))
            scan_id = cur.lastrowid
        if previous:
            old = PRIVATE_UPLOAD_DIR / previous["stored_name"]
            if old.exists() and old.name != stored:
                old.unlink()
        _clear_user_ai_rank_cache(uid)
        start_background_refresh(uid)
        return jsonify({
            "ok": True,
            "scan_id": scan_id,
            "score": ats_report["score"],
            "passed_count": sum(1 for c in ats_report["checks"] if c["passed"]),
            "total_checks": len(ats_report["checks"]),
            "roles_count": len([x for x in clean_roles.split(",") if x.strip()]),
            "skills_count": len([x for x in clean_keywords.split(",") if x.strip()]),
            "ai_notice": ai_notice,
            "ats_report": ats_report,
        })
    except Exception as exc:
        if destination.exists():
            destination.unlink()
        return jsonify({"ok": False, "error": f"No se pudo analizar el CV: {exc}"}), 422

@app.route("/api/cv/ats", methods=["POST"])
def api_cv_ats():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    with db() as con:
        cv = con.execute("SELECT original_name, stored_name, extracted_text FROM user_cvs WHERE user_id=?", (uid,)).fetchone()
    if not cv:
        return jsonify({"ok": False, "error": "Primero subí tu CV."}), 400
    path = PRIVATE_UPLOAD_DIR / cv["stored_name"]
    extracted = extract_cv_text(path, path.suffix.lower()) if path.exists() else cv["extracted_text"]
    report = analyze_cv_ats(extracted)
    with db() as con:
        cur = con.execute("INSERT INTO cv_ats_history(user_id,original_name,score,report_json) VALUES(?,?,?,?)",
                          (uid, cv["original_name"], report["score"], json.dumps(report, ensure_ascii=False)))
        scan_id = cur.lastrowid
    return jsonify({"ok": True, "scan_id": scan_id, "score": report["score"], "ats_report": report})

@app.route("/api/cv/delete", methods=["POST"])
def api_cv_delete():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    with db() as con:
        cv = con.execute("SELECT stored_name FROM user_cvs WHERE user_id=?", (uid,)).fetchone()
        con.execute("DELETE FROM user_cvs WHERE user_id=?", (uid,))
        con.execute("UPDATE user_preferences SET job_titles='',keywords='',sectors='',cv_profile_hash=NULL WHERE user_id=?", (uid,))
    if cv:
        f = PRIVATE_UPLOAD_DIR / cv["stored_name"]
        if f.exists():
            f.unlink()
    return jsonify({"ok": True})

@app.route("/api/preferences", methods=["GET", "POST"])
def api_preferences():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        job_titles = clean_profile_list(data.get("job_titles", ""))
        keywords = clean_profile_list(data.get("keywords", ""))
        sectors = clean_profile_list(data.get("sectors", ""))
        location = str(data.get("location", "Paraguay") or "").strip()
        mods = data.get("modalities", [])
        modality = ", ".join(normalize_modalities(mods))
        remote_allowed = 1 if data.get("remote_allowed") else 0
        with db() as con:
            cv = con.execute("SELECT extracted_text FROM user_cvs WHERE user_id=?", (uid,)).fetchone()
            profile_hash = cv_text_fingerprint(cv["extracted_text"]) if cv else None
            con.execute("""INSERT INTO user_preferences(user_id,job_titles,keywords,sectors,location,modality,remote_allowed,cv_profile_hash)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET
                    job_titles=excluded.job_titles, keywords=excluded.keywords,
                    sectors=excluded.sectors, location=excluded.location,
                    modality=excluded.modality, remote_allowed=excluded.remote_allowed,
                    cv_profile_hash=excluded.cv_profile_hash""",
                (uid, job_titles, keywords, sectors, location, modality, remote_allowed, profile_hash))
        _clear_user_ai_rank_cache(uid)
        start_background_refresh(uid)
        return jsonify({"ok": True, "message": "Preferencias guardadas y aplicadas."})
    with db() as con:
        pref = sync_cv_search_profile(con, uid)
    return jsonify({
        "ok": True,
        "preferences": dict(pref) if pref else {},
        "selected_modalities": normalize_modalities(pref["modality"] if pref else ""),
    })

@app.route("/api/applications", methods=["GET"])
def api_applications():
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    with db() as con:
        rows = [dict(r) for r in con.execute("""SELECT a.*, v.title, v.company, v.application_method, v.email,
            v.application_url, v.source_url FROM applications a JOIN vacancies v ON v.id=a.vacancy_id
            WHERE a.user_id=? ORDER BY a.applied_at DESC""", (uid,)).fetchall()]
    return jsonify({"ok": True, "applications": rows, "statuses": list(APPLICATION_STATUSES)})

@app.route("/api/applications/<int:aid>/status", methods=["POST"])
def api_application_status(aid):
    err = _api_auth_error()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    st = data.get("status", "Postulado")
    with db() as con:
        con.execute("UPDATE applications SET status=? WHERE id=? AND user_id=?", (st, aid, session["user_id"]))
    return jsonify({"ok": True})

@app.route("/api/vacancies/<int:vid>/apply", methods=["POST"])
def api_vacancy_apply(vid):
    err = _api_auth_error()
    if err:
        return err
    uid = session["user_id"]
    with db() as con:
        v = con.execute("SELECT * FROM vacancies WHERE id=?", (vid,)).fetchone()
        if not v:
            return jsonify({"ok": False, "error": "Vacante no encontrada."}), 404
        con.execute("INSERT INTO applications(user_id,vacancy_id,status,notes) VALUES(?,?,?,?)",
                    (uid, vid, "Postulado", "Postulación registrada desde dashboard"))
    return jsonify({"ok": True, "url": v["application_url"] or v["source_url"] or ""})

@app.route("/api/vacancies/<int:vid>/status", methods=["POST"])
def api_vacancy_status(vid):
    err = _api_auth_error()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    st = data.get("status", "Para postular")
    uid = session["user_id"]
    with db() as con:
        existing = con.execute("SELECT id FROM applications WHERE user_id=? AND vacancy_id=? ORDER BY id DESC LIMIT 1", (uid, vid)).fetchone()
        if existing:
            con.execute("UPDATE applications SET status=? WHERE id=?", (st, existing["id"]))
        else:
            con.execute("INSERT INTO applications(user_id,vacancy_id,status,notes) VALUES(?,?,?,?)", (uid, vid, st, "Estado actualizado desde dashboard"))
    return jsonify({"ok": True})

@app.route("/api/sources", methods=["GET", "POST"])
def api_sources():
    err = _api_auth_error()
    if err:
        return err
    if request.method == "POST":
        d = request.get_json(silent=True) or {}
        name = str(d.get("name", "")).strip()
        url_val = str(d.get("url", "")).strip()
        if not name:
            return jsonify({"ok": False, "error": "Ingresá el nombre del portal."}), 400
        with db() as con:
            if find_duplicate_source(con, name, url_val):
                return jsonify({"ok": False, "error": "Ese portal ya existe en tu base."}), 409
            con.execute("INSERT INTO sources(name,sector,source_type,url,method,frequency,status,notes) VALUES(?,?,?,?,?,?,?,?)",
                        (name, d.get("sector") or "General", d.get("source_type") or "Portal corporativo",
                         url_val, d.get("method") or "Portal público", d.get("frequency") or "Diaria",
                         d.get("status") or "Activo", d.get("notes") or ""))
        return jsonify({"ok": True})
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT * FROM sources ORDER BY name").fetchall()]
    return jsonify({"ok": True, "sources": rows})

@app.route("/api/sources/add-paraguay", methods=["POST"])
def api_add_paraguay_sources():
    err = _api_auth_error()
    if err:
        return err
    added, skipped = 0, 0
    with db() as con:
        for row in PARAGUAY_DEFAULT_PORTALS:
            if find_duplicate_source(con, row[0], row[3]):
                skipped += 1
            else:
                con.execute("INSERT INTO sources(name,sector,source_type,url,method,frequency,status,notes) VALUES(?,?,?,?,?,?,?,?)", row)
                added += 1
    if added and has_active_search_preferences(session.get("user_id")):
        start_background_refresh(session.get("user_id"))
    return jsonify({"ok": True, "added": added, "skipped": skipped})

@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    err = _api_auth_error()
    if err:
        return err
    uid = session.get("user_id")
    if not has_active_search_preferences(uid):
        return jsonify({"ok": False, "error": "Primero subí tu CV o configurá al menos un cargo o habilidad en Preferencias."}), 400
    started = start_background_refresh(uid)
    return jsonify({"ok": True, "started": started, "running": refresh_lock.locked()})

@app.route("/api/refresh/status", methods=["GET"])
def api_refresh_status():
    err = _api_auth_error()
    if err:
        return err
    last_refresh, summary = get_refresh_state()
    return jsonify({
        "running": refresh_lock.locked(),
        "last_refresh": last_refresh,
        "summary": summary,
        "new_count": get_latest_individual_new_count(),
        "progress": dict(refresh_progress),
    })


if __name__ == "__main__":
    ensure_local_ollama_service()
    init_db()
    start_refresh_scheduler()
    last_refresh, _ = get_refresh_state()
    if refresh_due(last_refresh):
        start_background_refresh()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8501"))
    frontend_port = os.environ.get("FRONTEND_PORT", "3000")
    if os.environ.get("JOBFINDER_OPEN_BROWSER") == "1":
        def open_browser():
            time.sleep(2.5)
            webbrowser.open(f"http://127.0.0.1:{frontend_port}/login?fresh=1")

        Thread(target=open_browser, daemon=True).start()
    try:
        app.run(host=host, port=port, debug=False)
    finally:
        stop_local_ollama_service()
