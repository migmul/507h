"""507h : suivi des 507 heures des intermittents du spectacle (application Flask)."""
import base64
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import shutil
import smtplib
import sqlite3
import ssl
import statistics
import struct
import threading
import time
import unicodedata
import zipfile
import subprocess
import sys
from aem import filename_hint, match_contracts, partial_reason, resolve_contract_number
from bulletin import filename_hint as bulletin_hint
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlparse

import segno
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from flask import (
    Flask, Response, abort, g, jsonify, redirect, render_template,
    request, send_file, session, url_for,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

# ===========================================================================
# Configuration
# ===========================================================================

APP_VERSION = "0.28.5"
BASE = Path(__file__).parent
load_dotenv(BASE / ".env")
INSTANCE = Path(os.environ.get("INSTANCE_DIR", str(BASE / "instance")))
INSTANCE.mkdir(parents=True, exist_ok=True)
DB_PATH = INSTANCE / "507h.db"
UPLOAD_DIR = INSTANCE / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True, mode=0o700)

# ===========================================================================
# Constantes et limites
# ===========================================================================

MAX_PDF = 10 * 1024 * 1024
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_IMPORT_CONTRACTS = 2000
MAX_CONTRACTS = 5000
MAX_DOCS_PER_CONTRACT = 12
MAX_DOCS_PER_USER = 2000
MAX_STORAGE_PER_USER = 2 * 1024 * 1024 * 1024
MAX_AUTH_BODY = 16 * 1024
KINDS = {"contrat", "aem", "bulletin"}
MAX_RIGHTS = 50
MAX_PAYMENTS = 1000
MAX_LIMITS = 10
MAX_TRAININGS = 200
MAX_REGISTER_PER_WINDOW = 10
MAX_UPLOADS_PER_WINDOW = 60
MAX_LOGIN_FAILS_PER_IP = 30
HOURS_TARGET = 507 # heures requises pour intermittence
TRAINING_CAP = 338 # max heures de formation par droit
HOURS_PER_DAY = 8 # heures par jour par défaut
CACHET_HOURS = 12 # durée par défaut d'un cachet
OPENING_TYPES = ("first", "renewal", "anticipated")
TOKEN_TTL = {"verify": 48 * 3600, "reset": 3600, "email_change": 24 * 3600}
TOTP_STEP = 30
EMAIL_RE = re.compile(r"^[^@\s<>,;\"']+@[^@\s<>,;\"']+\.[^@\s<>,;\"']+$")
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
AUTH_BODY_PATHS = {
    "/api/register", "/api/login", "/api/login/2fa", "/api/logout",
    "/api/email/send-verification", "/api/email/confirm",
    "/api/password/forgot", "/api/password/reset",
    "/api/2fa/setup", "/api/2fa/enable", "/api/2fa/disable", "/api/2fa/recovery",
    "/api/account/email", "/api/account/password", "/api/account/logout-all",
}


PERIODS = {"12m": "12 derniers mois", "year": "Année en cours", "prev_year": "Année précédente",
               "right": "Droit en cours", "all": "Depuis le début"}


LOGO_EMAIL = BASE / "static" / "img" / "logo-email.png"

# ===========================================================================
# Application Flask
# ===========================================================================

def load_secret(env_name, filename, generator):
    env = os.environ.get(env_name)
    if env:
        return env
    f = INSTANCE / filename
    if not f.exists():
        f.write_text(generator())
        f.chmod(0o600)
    return f.read_text().strip()


app = Flask(__name__)


app.config.update(
    SECRET_KEY=load_secret("SECRET_KEY", "secret_key", lambda: secrets.token_hex(32)),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("DEV") != "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=14),
    MAX_CONTENT_LENGTH=MAX_PDF + 1024 * 1024,
)


# Derrière un reverse proxy : lit l'IP, le protocole et l'hôte réels dans X-Forwarded-*
hops = int(os.environ.get("PROXY_HOPS", "0") or 0)


if hops:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)


FERNET = Fernet(load_secret("FILE_KEY", "file_key", lambda: Fernet.generate_key().decode()))
app.jinja_env.globals["app_version"] = APP_VERSION


if os.environ.get("MAIL_CONSOLE") == "1":
    app.logger.warning("MAIL_CONSOLE actif : le contenu des e-mails (liens compris) "
                       "est écrit dans les journaux.")


if os.environ.get("SMTP_HOST") and not os.environ.get("APP_BASE_URL"):
    app.logger.warning("SMTP_HOST défini sans APP_BASE_URL : l'envoi d'e-mails est désactivé.")

# ===========================================================================
# Base de données
# ===========================================================================

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    session_version INTEGER NOT NULL DEFAULT 0,
    email_verified INTEGER NOT NULL DEFAULT 0,
    totp_secret TEXT,
    totp_enabled INTEGER NOT NULL DEFAULT 0,
    totp_last_step INTEGER NOT NULL DEFAULT 0,
    default_annexe INTEGER NOT NULL DEFAULT 8 CHECK (default_annexe IN (8, 10)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS email_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK (purpose IN ('verify', 'reset', 'email_change')),
    token_hash TEXT NOT NULL UNIQUE,
    new_email TEXT,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_email_tokens_user ON email_tokens(user_id, purpose);
CREATE TABLE IF NOT EXISTS recovery_codes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recovery_user ON recovery_codes(user_id);
CREATE TABLE IF NOT EXISTS contracts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  employer TEXT NOT NULL,
  mission TEXT NOT NULL DEFAULT '',
  hours REAL NOT NULL CHECK (hours > 0),
  start_date TEXT NOT NULL,
  end_date TEXT NOT NULL,
  gross_cents INTEGER CHECK (gross_cents IS NULL OR gross_cents >= 0),
  net_cents INTEGER CHECK (net_cents IS NULL OR net_cents >= 0),
  comment TEXT NOT NULL DEFAULT '',
  job_title TEXT NOT NULL DEFAULT '',
  days_worked REAL CHECK (days_worked IS NULL OR days_worked > 0),
  annexe INTEGER NOT NULL DEFAULT 8 CHECK (annexe IN (8, 10)),
  cachets INTEGER CHECK (cachets IS NULL OR cachets > 0),
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_contracts_user_end ON contracts(user_id, end_date);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  contract_id INTEGER NOT NULL REFERENCES contracts(id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('contrat','aem','bulletin')),
  original_name TEXT NOT NULL,
  stored_name TEXT NOT NULL UNIQUE,
  size INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_documents_contract ON documents(contract_id);
CREATE TABLE IF NOT EXISTS rights (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  annexe INTEGER NOT NULL CHECK (annexe IN (8, 10)),
  opening_type TEXT NOT NULL DEFAULT 'renewal' CHECK (opening_type IN ('first','renewal','anticipated')),
  fct_date TEXT NOT NULL,
  start_date TEXT NOT NULL,
  anniversary_date TEXT,
  aj_net_cents INTEGER CHECK (aj_net_cents IS NULL OR aj_net_cents > 0),
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_rights_user ON rights(user_id, start_date);
CREATE TABLE IF NOT EXISTS payments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  paid_on TEXT NOT NULL,
  month_covered TEXT NOT NULL,
  amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
  days_paid INTEGER CHECK (days_paid IS NULL OR days_paid BETWEEN 0 AND 31),
  note TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id, paid_on);
CREATE TABLE IF NOT EXISTS day_limits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    employer_match TEXT NOT NULL,
    max_days INTEGER NOT NULL CHECK (max_days BETWEEN 1 AND 366)
);
CREATE INDEX IF NOT EXISTS idx_limits_user ON day_limits(user_id);
CREATE TABLE IF NOT EXISTS trainings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    hours REAL NOT NULL CHECK (hours > 0),
    paid_by_are INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_trainings_user ON trainings(user_id, end_date);
"""


def migrate_rights(c):
    cols = {r[1] for r in c.execute("PRAGMA table_info(are_rights)")}
    if not cols:        # installation neuve, ou déjà migrée
        return
    if "aj_net_cents" not in cols:
        c.execute("ALTER TABLE are_rights ADD COLUMN aj_net_cents INTEGER")
    c.execute(
        "INSERT INTO rights(user_id, annexe, fct_date, start_date, anniversary_date,"
        " aj_net_cents, opening_type)"
        " SELECT user_id, annexe, fct_date, start_date, anniversary_date,"
        " aj_net_cents, 'renewal' FROM are_rights")
    c.execute("ALTER TABLE are_rights RENAME TO are_rights_old")


def columns(c, table):
    return {r[1]: r for r in c.execute(f"PRAGMA table_info({table})")}


def add_column(c, table, name, ddl):
    """Ajoute la colonne si elle manque ; retourne True si elle vient d'être créée."""
    if name in columns(c, table):
        return False
    c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
    return True


def migrate():
    with sqlite3.connect(DB_PATH) as c:
        c.execute("PRAGMA journal_mode = WAL")      # réglage persistant : inutile à chaque connexion
        c.executescript(SCHEMA)
        add_column(c, "contracts", "comment", "TEXT NOT NULL DEFAULT ''")
        add_column(c, "users", "session_version", "INTEGER NOT NULL DEFAULT 0")
        add_column(c, "users", "email_verified", "INTEGER NOT NULL DEFAULT 0")
        add_column(c, "users", "totp_secret", "TEXT")
        add_column(c, "users", "totp_enabled", "INTEGER NOT NULL DEFAULT 0")
        add_column(c, "users", "totp_last_step", "INTEGER NOT NULL DEFAULT 0")
        if columns(c, "contracts")["gross_cents"][3] == 1:  # colonne encore NOT NULL -> reconstruction (v0.2)
            c.executescript("""
            BEGIN;
            CREATE TABLE contracts_new (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
              employer TEXT NOT NULL,
              mission TEXT NOT NULL DEFAULT '',
              hours REAL NOT NULL CHECK (hours > 0),
              start_date TEXT NOT NULL,
              end_date TEXT NOT NULL,
              gross_cents INTEGER CHECK (gross_cents IS NULL OR gross_cents >= 0),
              net_cents INTEGER CHECK (net_cents IS NULL OR net_cents >= 0),
              comment TEXT NOT NULL DEFAULT '',
              created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO contracts_new
              SELECT id, user_id, employer, mission, hours, start_date, end_date,
                     gross_cents, net_cents, comment, created_at FROM contracts;
            DROP TABLE contracts;
            ALTER TABLE contracts_new RENAME TO contracts;
            CREATE INDEX IF NOT EXISTS idx_contracts_user_end ON contracts(user_id, end_date);
            COMMIT;
            """)
        migrate_rights(c)
        add_column(c, "contracts", "job_title", "TEXT NOT NULL DEFAULT ''")
        add_column(c, "contracts", "days_worked", "REAL CHECK (days_worked IS NULL OR days_worked > 0)")
        if add_column(c, "users", "default_annexe",
                      "INTEGER NOT NULL DEFAULT 8 CHECK (default_annexe IN (8, 10))"):
            # reprend l'annexe du droit le plus récent, 8 à défaut
            c.execute("UPDATE users SET default_annexe = COALESCE((SELECT annexe FROM rights r"
                      " WHERE r.user_id = users.id ORDER BY start_date DESC, id DESC LIMIT 1), 8)")
        if add_column(c, "contracts", "annexe", "INTEGER NOT NULL DEFAULT 8 CHECK (annexe IN (8, 10))"):
            c.execute("UPDATE contracts SET annexe = (SELECT default_annexe FROM users"
                      " WHERE users.id = contracts.user_id)")
        add_column(c, "contracts", "cachets", "INTEGER CHECK (cachets IS NULL OR cachets > 0)")


migrate()


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    db = g.pop("db", None)
    if db:
        db.close()

# ===========================================================================
# Réponses JSON, sécurité et limitation des tentatives
# ===========================================================================

def err(msg, code=400):
    return jsonify(error=msg), code


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def check_csrf():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        sent = request.headers.get("X-CSRF-Token", "")
        if not sent or not secrets.compare_digest(sent.encode(), session.get("csrf", "").encode()):
            abort(403)


@app.before_request
def limit_auth_body():
    """Les formulaires d'authentification n'ont pas besoin de la limite de 11 Mo des PDF."""
    if (request.method == "POST" and request.path in AUTH_BODY_PATHS
            and (request.content_length or 0) > MAX_AUTH_BODY):
        return err("Requête d'authentification trop volumineuse", 413)
    return None


# Viewer PDF.js : script, worker et wasm du site uniquement ; il peut être affiché dans une page du site
PDFJS_CSP = (
    "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self' blob: data:; "
    "worker-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")


@app.after_request
def security_headers(resp):
    viewer = request.path.startswith("/static/pdfjs/")      # viewer PDF.js, affiché dans une modale du site
    resp.headers["Content-Security-Policy"] = PDFJS_CSP if viewer else (
        "default-src 'self'; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN" if viewer else "DENY"
    if request.path.startswith("/api/") or request.path in ("/", "/login"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.errorhandler(403)
def e403(_):
    return jsonify(error="Session expirée, recharge la page"), 403


@app.errorhandler(413)
def e413(_):
    return jsonify(error="Fichier trop volumineux (10 Mo max)"), 413


FAILS = {}                      # clé -> horodatages des tentatives récentes (en mémoire)
FAILS_LOCK = threading.Lock()   # Gunicorn utilise plusieurs threads
MAX_FAILS, WINDOW = 5, 900      # 5 échecs par fenêtre de 15 minutes
MAX_FAILS_KEYS = 5000


def _recent(key, window=WINDOW):
    """Horodatages encore valides, sans créer de clé. Le verrou doit être tenu."""
    now = time.time()
    return [t for t in FAILS.get(key, []) if now - t < window]


def _purge_expired():
    """Purge les compteurs expirés. Le verrou doit être tenu."""
    now = time.time()
    for key, values in list(FAILS.items()):
        if not values or now - values[-1] > WINDOW:
            del FAILS[key]


def _writable_recent(key, window=WINDOW):
    """Horodatages modifiables, ou None si le dictionnaire borné est plein. Verrou requis."""
    if key not in FAILS and len(FAILS) >= MAX_FAILS_KEYS:
        _purge_expired()
        if len(FAILS) >= MAX_FAILS_KEYS:
            return None             # ne jamais évincer un compteur encore actif
    recent = _recent(key, window)
    FAILS[key] = recent
    return recent


def too_many(key, limit=MAX_FAILS):
    """True si la limite est atteinte, ou si les compteurs pleins imposent de refuser."""
    with FAILS_LOCK:
        recent = _recent(key)
        if recent:
            FAILS[key] = recent
        else:
            FAILS.pop(key, None)
            if len(FAILS) >= MAX_FAILS_KEYS:
                _purge_expired()
                if len(FAILS) >= MAX_FAILS_KEYS:
                    return True
        return len(recent) >= limit


def record_fail(key):
    with FAILS_LOCK:
        recent = _writable_recent(key)
        if recent is not None:
            recent.append(time.time())


def clear_fails(key):
    with FAILS_LOCK:
        FAILS.pop(key, None)


def hit(key, limit, window=WINDOW):
    """Enregistre une tentative ; True si la limite est dépassée."""
    with FAILS_LOCK:
        recent = _writable_recent(key, window)
        if recent is None or len(recent) >= limit:
            return True
        recent.append(time.time())
        return False


def rate_key(prefix, value):
    """Clé de longueur fixe, sans conserver l'e-mail ou l'IP en clair en mémoire."""
    digest = hmac.new(app.config["SECRET_KEY"].encode(), str(value).encode(), hashlib.sha256).hexdigest()
    return f"{prefix}|{digest}"


DUMMY_HASH = generate_password_hash("dummy-password-for-timing")

# ===========================================================================
# Session et mots de passe
# ===========================================================================

def current_uid():
    uid = session.get("uid")
    if not uid:
        return None
    u = get_db().execute("SELECT session_version FROM users WHERE id=?", (uid,)).fetchone()
    if not u or u["session_version"] != session.get("sv"):
        session.clear()
        return None
    return uid


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if current_uid() is None:
            if request.path.startswith("/api/"):
                return jsonify(error="Non authentifié"), 401
            return redirect(url_for("login_page"))
        return f(*a, **kw)
    return wrapper


def valid_email(e):
    return len(e) <= 254 and bool(EMAIL_RE.match(e))


def check_password(uid, pwd):
    """None si le mot de passe est bon, sinon une réponse d'erreur."""
    key = f"acct|{uid}"
    if too_many(key):
        return err("Trop de tentatives, réessaie dans 15 minutes", 429)
    u = get_db().execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()
    if len(pwd) > 200 or not (u and check_password_hash(u["password_hash"], pwd)):
        record_fail(key)
        return err("Mot de passe actuel incorrect", 403)
    clear_fails(key)
    return None

# ===========================================================================
# E-mails et jetons de lien
# ===========================================================================

def hash_token(raw):
    return hmac.new(app.config["SECRET_KEY"].encode(), raw.encode(), hashlib.sha256).hexdigest()


def mail_mode():
    if os.environ.get("MAIL_CONSOLE") == "1":
        return "console"
    if os.environ.get("SMTP_HOST") and os.environ.get("APP_BASE_URL"):
        return "smtp"
    return None


def mail_enabled():
    return mail_mode() is not None


def base_url():
    # APP_BASE_URL uniquement : l'en-tête Host peut être falsifié
    return os.environ.get("APP_BASE_URL", "").rstrip("/") or request.host_url.rstrip("/")


def deliver(msg):
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    ctx = ssl.create_default_context()
    try:
        if os.environ.get("SMTP_SSL") == "1":
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            if os.environ.get("SMTP_STARTTLS", "1") == "1":
                server.starttls(context=ctx)
        with server:
            user = os.environ.get("SMTP_USER")
            if user:
                server.login(user, os.environ.get("SMTP_PASSWORD", ""))
            server.send_message(msg)
    except Exception:
        app.logger.exception("Échec d'envoi d'e-mail")


def send_mail(to, subject, text, html=None):
    if os.environ.get("MAIL_CONSOLE") == "1":
        app.logger.warning("MAIL à %s : %s\n%s", to, subject, text)
    if mail_mode() != "smtp":
        return
    sender = os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER", "")
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    # identifiant de message au domaine de l'expéditeur (meilleure cohérence avec SPF et DKIM)
    domain = parseaddr(sender)[1].split("@")[-1] or urlparse(os.environ["APP_BASE_URL"]).hostname
    msg["Message-ID"] = make_msgid(domain=domain)
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    threading.Thread(target=deliver, args=(msg,), daemon=True).start()


def action_mail_context(subject, **fields):
    site = base_url()
    return {"subject": subject, "site_url": site,
            "logo_url": f"{site}/static/img/logo-email.png" if LOGO_EMAIL.exists() else None,
            **fields}


def send_action_mail(to, subject, **fields):
    """E-mail d'action : titre, introduction, bouton, validité, mise en garde, version HTML et texte."""
    ctx = action_mail_context(subject, **fields)
    send_mail(to, subject, render_template("mail/action.txt", **ctx),
              render_template("mail/action.html", **ctx))


def make_token(db, uid, purpose, new_email=None):
    raw = secrets.token_urlsafe(32)
    db.execute("DELETE FROM email_tokens WHERE expires_at < ?", (int(time.time()),))
    db.execute("DELETE FROM email_tokens WHERE user_id=? AND purpose=?", (uid, purpose))
    db.execute(
        "INSERT INTO email_tokens(user_id, purpose, token_hash, new_email, expires_at)"
        " VALUES (?,?,?,?,?)",
        (uid, purpose, hash_token(raw), new_email, int(time.time()) + TOKEN_TTL[purpose]))
    db.commit()
    return raw


def consume_token(db, raw, purposes):
    """Consomme atomiquement le jeton : deux requêtes concurrentes ne peuvent pas le lire toutes les deux."""
    if not raw or len(raw) > 200 or not purposes:
        return None
    marks = ",".join("?" * len(purposes))
    row = db.execute(
        f"DELETE FROM email_tokens WHERE token_hash=? AND purpose IN ({marks}) RETURNING *",
        (hash_token(raw), *purposes)).fetchone()
    db.commit()
    return row if row and row["expires_at"] >= time.time() else None


def send_verification(uid, email):
    raw = make_token(get_db(), uid, "verify")
    send_action_mail(
        email, "507h – Confirme ton adresse e-mail",
        heading="Confirme ton adresse e-mail",
        intro="Bienvenue sur 507h ! Confirme ton adresse pour finaliser ton inscription "
              "et pouvoir récupérer ton mot de passe en cas d'oubli.",
        button="Confirmer mon adresse",
        link=f"{base_url()}/verify#token={raw}",
        expires="Ce lien est valable 48 heures.",
        outro="Si tu n'as pas créé de compte sur 507h, tu peux ignorer ce message.",
        preheader="Un clic pour confirmer ton adresse e-mail.")

# ===========================================================================
# Double authentification : fonctions communes (TOTP, RFC 6238)
# ===========================================================================

def totp_at(secret_b32, step):
    h = hmac.new(base64.b32decode(secret_b32), struct.pack(">Q", step), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return f"{(struct.unpack('>I', h[o:o + 4])[0] & 0x7FFFFFFF) % 1000000:06d}"


def check_totp(secret_b32, code, last_step):
    """Retourne le pas de temps validé, ou None. Refuse un pas déjà utilisé."""
    code = re.sub(r"\s", "", str(code or ""))
    if not re.fullmatch(r"\d{6}", code):
        return None
    now_step = int(time.time() // TOTP_STEP)
    for step in (now_step - 1, now_step, now_step + 1):
        if step > (last_step or 0) and hmac.compare_digest(totp_at(secret_b32, step), code):
            return step
    return None


def new_recovery_codes(db, uid, n=10):
    db.execute("DELETE FROM recovery_codes WHERE user_id=?", (uid,))
    codes = []
    for _ in range(n):
        raw = secrets.token_hex(6)
        codes.append("-".join(raw[i:i + 4] for i in (0, 4, 8)))
        db.execute("INSERT INTO recovery_codes(user_id, code_hash) VALUES (?,?)",
                   (uid, hash_token(raw)))
    return codes


def verify_second_factor(db, uid, code):
    """Retourne 'totp', 'recovery' ou None."""
    u = db.execute("SELECT totp_secret, totp_last_step FROM users"
                   " WHERE id=? AND totp_enabled=1", (uid,)).fetchone()
    if not u:
        return None
    raw = str(code or "").strip()
    try:
        secret = FERNET.decrypt(u["totp_secret"].encode()).decode()
    except InvalidToken:
        app.logger.error("Secret TOTP illisible pour l'utilisateur %s (FILE_KEY modifiée ?)", uid)
        return None
    step = check_totp(secret, raw, u["totp_last_step"])
    if step:
        # La condition dans l'UPDATE empêche deux threads de valider le même pas TOTP.
        cur = db.execute("UPDATE users SET totp_last_step=? WHERE id=? AND totp_last_step < ?",
                         (step, uid, step))
        db.commit()
        if cur.rowcount == 1:
            return "totp"
        return None
    cleaned = re.sub(r"[\s-]", "", raw).lower()
    if re.fullmatch(r"[0-9a-f]{12}", cleaned):
        cur = db.execute("DELETE FROM recovery_codes WHERE user_id=? AND code_hash=?",
                         (uid, hash_token(cleaned)))
        db.commit()
        if cur.rowcount:
            return "recovery"
    return None


def second_factor_ok(db, uid, code):
    """Retourne (type, None) si valide, sinon (None, réponse d'erreur)."""
    key = f"2fa|{uid}"
    if too_many(key):
        return None, err("Trop de tentatives, réessaie dans 15 minutes", 429)
    kind = verify_second_factor(db, uid, code)
    if not kind:
        record_fail(key)
        return None, err("Code incorrect", 403)
    clear_fails(key)
    return kind, None

# ===========================================================================
# Pages HTML
# ===========================================================================

@app.get("/")
@login_required
def dashboard():
    return render_template("dashboard.html")


@app.get("/login")
def login_page():
    if current_uid():
        return redirect(url_for("dashboard"))
    return render_template("auth.html")


@app.get("/intermittence")
@login_required
def intermittence_page():
    return render_template("intermittence.html")


@app.get("/stats")
@login_required
def stats_page():
    return render_template("stats.html")


@app.get("/account")
@login_required
def account_page():
    return render_template("account.html")


@app.get("/forgot")
def forgot_page():
    return render_template("forgot.html")


@app.get("/reset")
def reset_page():
    return render_template("reset.html")


@app.get("/verify")
def verify_page():
    return render_template("confirm.html")


@app.get("/healthz")
def healthz():
    get_db().execute("SELECT 1").fetchone()
    return jsonify(status="ok")


@app.context_processor
def inject_mail_state():
    unverified = False
    uid = session.get("uid")
    if uid and mail_enabled():
        r = get_db().execute("SELECT email_verified FROM users WHERE id=?", (uid,)).fetchone()
        unverified = bool(r) and not r["email_verified"]
    return {"email_unverified": unverified, "mail_on": mail_enabled()}

# ===========================================================================
# API : connexion et inscription
# ===========================================================================

def finish_login(uid, session_version):
    session.clear()
    session.permanent = True
    session["uid"] = uid
    session["sv"] = session_version
    csrf_token()


@app.post("/api/register")
def register():
    ip_key = rate_key("register-ip", request.remote_addr or "")
    if hit(ip_key, MAX_REGISTER_PER_WINDOW):
        return err("Trop de créations de compte, réessaie dans 15 minutes", 429)
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    pwd = str(data.get("password", ""))
    if not valid_email(email):
        return err("Email invalide")
    if not (12 <= len(pwd) <= 200):
        return err("Mot de passe : 12 caractères minimum")
    if pwd != str(data.get("password_confirm", "")):
        return err("Les mots de passe ne correspondent pas")
    db = get_db()
    try:
        cur = db.execute("INSERT INTO users(email, password_hash) VALUES (?, ?)",
                         (email, generate_password_hash(pwd)))
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return err("Impossible de créer ce compte", 409)
    if mail_enabled():
        send_verification(cur.lastrowid, email)
    finish_login(cur.lastrowid, 0)
    return jsonify(ok=True), 201


@app.post("/api/login")
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email", "")).strip().lower()
    pwd = str(data.get("password", ""))
    ip_key = rate_key("login-ip", request.remote_addr or "")
    key = rate_key("login", f"{request.remote_addr or ''}|{email}")
    if too_many(ip_key, MAX_LOGIN_FAILS_PER_IP) or too_many(key):
        return err("Trop de tentatives, réessaie dans 15 minutes", 429)
    # Borne le travail de hachage même si le serveur a accepté un corps sans Content-Length.
    if len(email) > 254 or len(pwd) > 200:
        record_fail(ip_key)
        record_fail(key)
        return err("Identifiants incorrects", 401)
    u = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    ok = check_password_hash(u["password_hash"] if u else DUMMY_HASH, pwd)
    if not (u and ok):
        record_fail(ip_key)
        record_fail(key)
        return err("Identifiants incorrects", 401)
    clear_fails(key)
    if u["totp_enabled"]:
        # mot de passe correct : on attend le second facteur, sans ouvrir de session
        csrf = session.get("csrf")      # conserve le jeton CSRF de la page de connexion
        session.clear()
        session["csrf"] = csrf or secrets.token_urlsafe(32)
        session["pending_uid"] = u["id"]
        session["pending_at"] = int(time.time())
        return jsonify(needs_2fa=True)
    finish_login(u["id"], u["session_version"])
    return jsonify(ok=True)


@app.post("/api/login/2fa")
def login_2fa():
    uid = session.get("pending_uid")
    if not uid or time.time() - session.get("pending_at", 0) > 300:
        session.pop("pending_uid", None)
        session.pop("pending_at", None)
        return err("Session expirée, recommence la connexion", 401)
    db = get_db()
    _, bad = second_factor_ok(db, uid, (request.get_json(silent=True) or {}).get("code"))
    if bad:
        return bad
    u = db.execute("SELECT id, session_version FROM users WHERE id=?", (uid,)).fetchone()
    finish_login(u["id"], u["session_version"])
    return jsonify(ok=True)


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)

# ===========================================================================
# API : vérification de l'e-mail et mot de passe oublié
# ===========================================================================

@app.post("/api/email/send-verification")
@login_required
def resend_verification():
    if not mail_enabled():
        return err("L'envoi d'e-mails n'est pas configuré sur ce serveur", 503)
    db, uid = get_db(), session["uid"]
    u = db.execute("SELECT email, email_verified FROM users WHERE id=?", (uid,)).fetchone()
    if u["email_verified"]:
        return jsonify(ok=True, message="Adresse déjà vérifiée.")
    if hit(f"verify|{uid}", 3):
        return err("Trop de demandes, réessaie dans 15 minutes", 429)
    send_verification(uid, u["email"])
    return jsonify(ok=True, message="Lien envoyé. Pense à vérifier tes courriers indésirables.")


@app.post("/api/email/confirm")
def confirm_email():
    db = get_db()
    row = consume_token(db, str((request.get_json(silent=True) or {}).get("token", "")),
                        ("verify", "email_change"))
    if not row:
        return err("Lien invalide ou expiré")
    try:
        if row["purpose"] == "verify":
            db.execute("UPDATE users SET email_verified=1 WHERE id=?", (row["user_id"],))
        else:
            db.execute("UPDATE users SET email=?, email_verified=1 WHERE id=?",
                       (row["new_email"], row["user_id"]))
            db.execute("DELETE FROM email_tokens WHERE user_id=?", (row["user_id"],))
        db.commit()
    except sqlite3.IntegrityError:
        db.rollback()
        return err("Cette adresse est déjà utilisée par un autre compte", 409)
    return jsonify(ok=True, kind=row["purpose"])


@app.post("/api/password/forgot")
def forgot_password():
    if not mail_enabled():
        return err("L'envoi d'e-mails n'est pas configuré sur ce serveur", 503)
    email = str((request.get_json(silent=True) or {}).get("email", "")).strip().lower()
    if (hit(rate_key("forgot-ip", request.remote_addr or ""), 10)
            or hit(rate_key("forgot", email), 3)):
        return err("Trop de demandes, réessaie dans 15 minutes", 429)
    if valid_email(email):
        db = get_db()
        u = db.execute("SELECT id FROM users WHERE email=? AND email_verified=1", (email,)).fetchone()
        if u:
            raw = make_token(db, u["id"], "reset")
            send_action_mail(
                email, "507h – Réinitialisation du mot de passe",
                heading="Choisis un nouveau mot de passe",
                intro="Tu as demandé la réinitialisation du mot de passe de ton compte 507h.",
                button="Choisir un nouveau mot de passe",
                link=f"{base_url()}/reset#token={raw}",
                expires="Ce lien est valable 1 heure et ne peut servir qu'une fois.",
                outro="Si tu n'es pas à l'origine de cette demande, ignore ce message : ton mot de passe "
                      "ne changera pas. Après un changement, tous tes appareils sont déconnectés.",
                preheader="Lien valable 1 heure pour choisir un nouveau mot de passe.")
    return jsonify(ok=True, message="Si un compte vérifié existe pour cette adresse, "
                                    "un e-mail vient d'être envoyé.")


@app.post("/api/password/reset")
def reset_password():
    d = request.get_json(silent=True) or {}
    pwd = str(d.get("password", ""))
    if not (12 <= len(pwd) <= 200):
        return err("Mot de passe : 12 caractères minimum")
    if pwd != str(d.get("password_confirm", "")):
        return err("Les mots de passe ne correspondent pas")
    db = get_db()
    row = consume_token(db, str(d.get("token", "")), ("reset",))
    if not row:
        return err("Lien invalide ou expiré")
    db.execute("UPDATE users SET password_hash=?, session_version=session_version+1 WHERE id=?",
               (generate_password_hash(pwd), row["user_id"]))
    db.commit()
    session.clear()
    return jsonify(ok=True)

# ===========================================================================
# API : double authentification
# ===========================================================================

@app.post("/api/2fa/setup")
@login_required
def twofa_setup():
    db, uid = get_db(), session["uid"]
    bad = check_password(uid, str((request.get_json(silent=True) or {}).get("password", "")))
    if bad:
        return bad
    if db.execute("SELECT totp_enabled FROM users WHERE id=?", (uid,)).fetchone()[0]:
        return err("La double authentification est déjà activée")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    db.execute("UPDATE users SET totp_secret=?, totp_enabled=0, totp_last_step=0 WHERE id=?",
               (FERNET.encrypt(secret.encode()).decode(), uid))
    db.commit()
    return jsonify(secret=secret)


@app.get("/api/2fa/qr.svg")
@login_required
def twofa_qr():
    u = get_db().execute("SELECT email, totp_secret, totp_enabled FROM users WHERE id=?",
                         (session["uid"],)).fetchone()
    if not u or not u["totp_secret"] or u["totp_enabled"]:
        abort(404)
    secret = FERNET.decrypt(u["totp_secret"].encode()).decode()
    label = quote(f"507h:{u['email']}", safe="@:")
    uri = f"otpauth://totp/{label}?secret={secret}&issuer=507h&algorithm=SHA1&digits=6&period=30"
    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="svg", scale=6, border=2,
                                    dark="#000000", light="#ffffff")
    return Response(buf.getvalue(), mimetype="image/svg+xml")


@app.post("/api/2fa/enable")
@login_required
def twofa_enable():
    db, uid = get_db(), session["uid"]
    if hit(f"2fa-setup|{uid}", 10):
        return err("Trop de tentatives, réessaie dans 15 minutes", 429)
    u = db.execute("SELECT totp_secret, totp_enabled FROM users WHERE id=?", (uid,)).fetchone()
    if not u["totp_secret"] or u["totp_enabled"]:
        return err("Lance d'abord la configuration")
    secret = FERNET.decrypt(u["totp_secret"].encode()).decode()
    step = check_totp(secret, (request.get_json(silent=True) or {}).get("code"), 0)
    if not step:
        return err("Code incorrect")
    codes = new_recovery_codes(db, uid)
    db.execute("UPDATE users SET totp_enabled=1, totp_last_step=? WHERE id=?", (step, uid))
    db.commit()
    bump_sessions(db, uid)      # déconnecte les autres appareils, garde celui-ci
    return jsonify(recovery_codes=codes)


@app.post("/api/2fa/disable")
@login_required
def twofa_disable():
    db, uid = get_db(), session["uid"]
    d = request.get_json(silent=True) or {}
    bad = check_password(uid, str(d.get("password", "")))
    if bad:
        return bad
    _, bad = second_factor_ok(db, uid, d.get("code"))
    if bad:
        return bad
    db.execute("UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_last_step=0 WHERE id=?", (uid,))
    db.execute("DELETE FROM recovery_codes WHERE user_id=?", (uid,))
    db.commit()
    return jsonify(ok=True)


@app.post("/api/2fa/recovery")
@login_required
def twofa_recovery():
    db, uid = get_db(), session["uid"]
    d = request.get_json(silent=True) or {}
    bad = check_password(uid, str(d.get("password", "")))
    if bad:
        return bad
    _, bad = second_factor_ok(db, uid, d.get("code"))
    if bad:
        return bad
    codes = new_recovery_codes(db, uid)
    db.commit()
    return jsonify(recovery_codes=codes)

# ===========================================================================
# API : compte
# ===========================================================================

def bump_sessions(db, uid):
    db.execute("UPDATE users SET session_version = session_version + 1 WHERE id=?", (uid,))
    db.commit()
    session["sv"] = db.execute("SELECT session_version FROM users WHERE id=?", (uid,)).fetchone()[0]


@app.get("/api/account")
@login_required
def account_info():
    db, uid = get_db(), session["uid"]
    u = db.execute("SELECT email, created_at, email_verified, totp_enabled, default_annexe"
                   " FROM users WHERE id=?", (uid,)).fetchone()
    nc = db.execute("SELECT COUNT(*) FROM contracts WHERE user_id=?", (uid,)).fetchone()[0]
    nd = db.execute("SELECT COUNT(*) FROM documents WHERE user_id=?", (uid,)).fetchone()[0]
    left = db.execute("SELECT COUNT(*) FROM recovery_codes WHERE user_id=?", (uid,)).fetchone()[0]
    return jsonify(email=u["email"], created_at=u["created_at"], contracts=nc, documents=nd,
                   email_verified=bool(u["email_verified"]), totp_enabled=bool(u["totp_enabled"]),
                   recovery_left=left, mail_enabled=mail_enabled(),
                   default_annexe=u["default_annexe"])


@app.post("/api/account/email")
@login_required
def change_email():
    d = request.get_json(silent=True) or {}
    db, uid = get_db(), session["uid"]
    email = str(d.get("email", "")).strip().lower()
    if not valid_email(email):
        return err("Email invalide")
    if hit(f"emailchg|{uid}", 5):
        return err("Trop de demandes, réessaie plus tard", 429)
    bad = check_password(uid, str(d.get("password", "")))
    if bad:
        return bad
    if not mail_enabled():
        try:
            db.execute("UPDATE users SET email=?, email_verified=0 WHERE id=?", (email, uid))
            db.execute("DELETE FROM email_tokens WHERE user_id=?", (uid,))
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            return err("Cette adresse n'est pas disponible", 409)
        return jsonify(ok=True, message="Adresse e-mail mise à jour.")
    taken = db.execute("SELECT 1 FROM users WHERE email=? AND id<>?", (email, uid)).fetchone()
    if not taken:       # même réponse dans tous les cas : pas de fuite sur les adresses existantes
        raw = make_token(db, uid, "email_change", email)
        send_action_mail(
            email, "507h – Confirme ta nouvelle adresse e-mail",
            heading="Confirme ta nouvelle adresse",
            intro="Tu as demandé à utiliser cette adresse pour ton compte 507h. "
                  "Confirme-la pour que le changement soit pris en compte.",
            button="Confirmer la nouvelle adresse",
            link=f"{base_url()}/verify#token={raw}",
            expires="Ce lien est valable 24 heures. Ton ancienne adresse reste valable jusqu'à la confirmation.",
            outro="Si tu n'es pas à l'origine de cette demande, ignore ce message : rien ne changera.",
            preheader="Confirme ta nouvelle adresse e-mail 507h.")
    return jsonify(ok=True, message="Un lien de confirmation vient d'être envoyé à la nouvelle "
                                    "adresse. Ton adresse actuelle reste valable jusqu'à sa confirmation.")


@app.post("/api/account/password")
@login_required
def change_password():
    d = request.get_json(silent=True) or {}
    uid = session["uid"]
    current, new = str(d.get("current", "")), str(d.get("new", ""))
    if not (12 <= len(new) <= 200):
        return err("Nouveau mot de passe : 12 caractères minimum")
    if new != str(d.get("confirm", "")):
        return err("Les mots de passe ne correspondent pas")
    if new == current:
        return err("Le nouveau mot de passe doit être différent de l'ancien")
    bad = check_password(uid, current)
    if bad:
        return bad
    db = get_db()
    db.execute("UPDATE users SET password_hash=? WHERE id=?",
               (generate_password_hash(new), uid))
    bump_sessions(db, uid)   # déconnecte les autres appareils, garde celui-ci
    return jsonify(ok=True)


@app.post("/api/account/logout-all")
@login_required
def logout_all():
    bump_sessions(get_db(), session["uid"])
    return jsonify(ok=True)


@app.post("/api/account/preferences")
@login_required
def save_preferences():
    d = request.get_json(silent=True) or {}
    try:
        annexe = int(d.get("default_annexe"))
    except (TypeError, ValueError, OverflowError):
        return err("Annexe invalide")
    if annexe not in (8, 10):
        return err("Annexe invalide")
    db = get_db()
    db.execute("UPDATE users SET default_annexe=? WHERE id=?", (annexe, session["uid"]))
    db.commit()
    return jsonify(ok=True)


@app.get("/api/account/export")
@login_required
def export_account():
    db, uid = get_db(), session["uid"]
    u = db.execute("SELECT email, created_at FROM users WHERE id=?", (uid,)).fetchone()
    docs = db.execute("SELECT * FROM documents WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    by_contract = {}
    for d in docs:
        by_contract.setdefault(d["contract_id"], []).append(doc_to_dict(d))
    contracts = [row_to_dict(r, by_contract.get(r["id"], [])) for r in db.execute(
        "SELECT * FROM contracts WHERE user_id=? ORDER BY end_date DESC", (uid,))]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("507h-export.json", json.dumps(
            {"version": APP_VERSION, "email": u["email"], "created_at": u["created_at"],
             "droits_are": [{k: v for k, v in x.items() if k in (
                 "annexe", "opening_type", "fct_date", "start_date", "note")}
                 | {"anniversary_date": x["anniversary_input"], "aj_net": x["aj_net"]}
                 for x in rights_history(db, uid)],
             "virements": [{k: v for k, v in p.items() if k != "id"}
                           for p in payments_list(db, uid)],
             "plafonds": [{"label": r["label"], "employer_match": r["employer_match"],
                           "max_days": r["max_days"]}
                          for r in db.execute("SELECT * FROM day_limits WHERE user_id=? ORDER BY id",
                                              (uid,))],
             "formations": [{k: v for k, v in t.items() if k != "id"}
                            for t in trainings_list(db, uid)],
             "contracts": contracts}, ensure_ascii=False, indent=2))
        for d in docs:
            try:
                raw = FERNET.decrypt((UPLOAD_DIR / str(uid) / d["stored_name"]).read_bytes())
            except (FileNotFoundError, InvalidToken):
                continue
            z.writestr(f"documents/{d['id']}_{d['kind']}_{d['original_name']}", raw)
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True,
                     download_name="507h-export.zip")


@app.post("/api/account/import")
@login_required
def import_data():
    if (request.content_length or 0) > MAX_IMPORT_BYTES:
        return err("Fichier trop volumineux (2 Mo max)", 413)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return err("Fichier JSON invalide")
    items = data.get("contracts", [])
    raw_rights = data.get("droits_are")
    if raw_rights is None and data.get("droit_are"):       # ancien format (0.4 à 0.6)
        raw_rights = [data["droit_are"]]
    raw_pay = data.get("virements", [])
    raw_limits = data.get("plafonds", [])
    raw_train = data.get("formations", [])
    for name, lst in (("contracts", items), ("droits_are", raw_rights or []),
                      ("virements", raw_pay), ("plafonds", raw_limits),
                      ("formations", raw_train)):
        if not isinstance(lst, list):
            return err(f"Format inattendu : « {name} » doit être une liste")
    if max(len(items), len(raw_rights or []), len(raw_pay), len(raw_limits), len(raw_train)) > MAX_IMPORT_CONTRACTS:
        return err(f"{MAX_IMPORT_CONTRACTS} éléments maximum par liste")

    errors, contracts, rights, pays, limits, trains = [], [], [], [], [], []
    for label, src, dst, fn in (("Contrat", items, contracts, parse_contract),
                                ("Droit", raw_rights or [], rights, parse_rights),
                                ("Virement", raw_pay, pays, parse_payment),
                                ("Plafond", raw_limits, limits, parse_limit),
                                ("Formation", raw_train, trains, parse_training)):
        for i, it in enumerate(src, 1):
            try:
                dst.append(fn(it))
            except ValueError as e:
                errors.append(f"{label} n°{i} : {e}")
    if errors:
        return jsonify(error="Import refusé, rien n'a été modifié", details=errors[:10]), 400
    if not (contracts or rights or pays or limits or trains):
        return err("Aucune donnée à importer dans ce fichier")

    db, uid = get_db(), session["uid"]
    seen_c = {(r["employer"].lower(), r["mission"], r["start_date"], r["end_date"], r["hours"])
              for r in db.execute("SELECT employer, mission, start_date, end_date, hours"
                                  " FROM contracts WHERE user_id=?", (uid,))}
    seen_r = {(r["annexe"], r["fct_date"], r["start_date"]) for r in db.execute(
        "SELECT annexe, fct_date, start_date FROM rights WHERE user_id=?", (uid,))}
    seen_p = {(r["paid_on"], r["month_covered"], r["amount_cents"]) for r in db.execute(
        "SELECT paid_on, month_covered, amount_cents FROM payments WHERE user_id=?", (uid,))}
    seen_l = {(r["label"].lower(), r["employer_match"].lower()) for r in db.execute(
        "SELECT label, employer_match FROM day_limits WHERE user_id=?", (uid,))}
    seen_t = {(r["title"].lower(), r["start_date"], r["end_date"], r["hours"]) for r in db.execute(
        "SELECT title, start_date, end_date, hours FROM trainings WHERE user_id=?", (uid,))}

    def fresh(values, seen, key):
        out, dup = [], 0
        for v in values:
            k = key(v)
            if k in seen:
                dup += 1
            else:
                seen.add(k)
                out.append(v)
        return out, dup

    # contrat : (employeur, mission, heures, début, fin, ...) ; droit : (annexe, FCT, début, ...)
    # virement : (date, mois, montant, ...) ; plafond : (nom, texte, max) ; formation : (titre, organisme, heures, début, fin, ...)
    new_c, d1 = fresh(contracts, seen_c, lambda v: (v[0].lower(), v[1], v[3], v[4], v[2]))
    new_r, d2 = fresh(rights, seen_r, lambda v: (v[0], v[1], v[2]))
    new_p, d3 = fresh(pays, seen_p, lambda v: (v[0], v[1], v[2]))
    new_l, d4 = fresh(limits, seen_l, lambda v: (v[0].lower(), v[1].lower()))
    new_t, d5 = fresh(trains, seen_t, lambda v: (v[0].lower(), v[3], v[4], v[2]))
    dup = d1 + d2 + d3 + d4 + d5

    caps = (("contracts", new_c, MAX_CONTRACTS), ("rights", new_r, MAX_RIGHTS),
            ("payments", new_p, MAX_PAYMENTS), ("day_limits", new_l, MAX_LIMITS),
            ("trainings", new_t, MAX_TRAININGS))
    for table, new, cap in caps:
        have = db.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id=?", (uid,)).fetchone()[0]
        if have + len(new) > cap:
            return err("Limite de contrats, de droits, de virements, de plafonds ou de formations dépassée")
    try:
        db.executemany(
            "INSERT INTO contracts(user_id, employer, mission, hours, start_date, end_date,"
            " gross_cents, net_cents, comment, job_title, days_worked, annexe, cachets)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(uid, *v) for v in new_c])
        db.executemany(RIGHT_INSERT, [(uid, *v) for v in new_r])
        db.executemany(PAYMENT_INSERT, [(uid, *v) for v in new_p])
        db.executemany("INSERT INTO day_limits(user_id, label, employer_match, max_days)"
                       " VALUES (?,?,?,?)", [(uid, *v) for v in new_l])
        db.executemany(
            "INSERT INTO trainings(user_id, title, provider, hours, start_date, end_date,"
            " paid_by_are) VALUES (?,?,?,?,?,?,?)",
            [(uid, v[0], v[1], v[2], v[3], v[4], v[5]) for v in new_t])
        db.commit()
    except sqlite3.Error:
        db.rollback()
        return err("Erreur lors de l'import, rien n'a été modifié", 500)
    return jsonify(added=len(new_c), rights=len(new_r), payments=len(new_p),
                   limits=len(new_l), trainings=len(new_t), duplicates=dup)


@app.delete("/api/account")
@login_required
def delete_account():
    d = request.get_json(silent=True) or {}
    uid = session["uid"]
    if d.get("confirm") != "SUPPRIMER":
        return err("Tape SUPPRIMER pour confirmer")
    bad = check_password(uid, str(d.get("password", "")))
    if bad:
        return bad
    db = get_db()
    db.execute("DELETE FROM users WHERE id=?", (uid,))   # cascade : contrats + documents
    db.commit()
    shutil.rmtree(UPLOAD_DIR / str(uid), ignore_errors=True)
    session.clear()
    return jsonify(ok=True)

# ===========================================================================
# Contrats et documents
# ===========================================================================

SAFE_ENV = ("PATH", "HOME", "LANG", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__")
PDF_HEADER_WINDOW = 1024        # la spécification admet des octets avant « %PDF- » dans les 1 024 premiers


def aem_env():
    """Environnement du sous-processus : ce dont Python a besoin, jamais les secrets (clés, mot de passe SMTP)."""
    env = {k: v for k, v in os.environ.items() if k in SAFE_ENV or k.startswith(("LC_", "PYTHON"))}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def clean_pdf(data):
    """Le PDF à partir de son en-tête (octets parasites retirés), ou None si ce n'est pas un PDF."""
    start = data.find(b"%PDF-", 0, PDF_HEADER_WINDOW)
    if start < 0:
        app.logger.warning("Fichier refusé : en-tête PDF introuvable (début du fichier : %r)", data[:16])
        return None
    return data[start:]

def to_cents(v):
    if v is None or str(v).strip() == "":
        return None
    try:
        d = Decimal(str(v).replace(",", "."))
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError("Montant invalide")
    if not d.is_finite():
        raise ValueError("Montant invalide")
    if d < 0 or d > Decimal("10000000"):
        raise ValueError("Montant hors limites")
    try:
        return int((d * 100).to_integral_value())
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError("Montant invalide")


def parse_contract(data):
    if not isinstance(data, dict):
        raise ValueError("Données invalides")
    employer = " ".join(str(data.get("employer", "")).split())
    mission = str(data.get("mission", "") or "").strip()
    comment = str(data.get("comment", "") or "").strip()
    job_title = " ".join(str(data.get("job_title", "") or "").split())
    if not employer or len(employer) > 120:
        raise ValueError("Employeur requis (120 caractères max)")
    if len(mission) > 160:
        raise ValueError("Mission : 160 caractères max")
    if len(comment) > 500:
        raise ValueError("Commentaire : 500 caractères max")
    if len(job_title) > 80:
        raise ValueError("Poste : 80 caractères max")

    try:
        annexe = int(data.get("annexe") or 8)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Annexe invalide")
    if annexe not in (8, 10):
        raise ValueError("Annexe invalide")

    raw_cachets = data.get("cachets")
    cachets = None
    if raw_cachets not in (None, ""):
        if annexe != 10:
            raise ValueError("Les cachets concernent l'annexe 10")
        try:
            value = float(str(raw_cachets).replace(",", "."))
        except (ValueError, OverflowError):
            raise ValueError("Nombre de cachets invalide")
        if (not math.isfinite(value) or not value.is_integer()
                or not (1 <= value <= 1000 / CACHET_HOURS)):
            raise ValueError(f"Nombre de cachets : entier de 1 à {1000 // CACHET_HOURS}")
        cachets = int(value)
        hours = float(cachets * CACHET_HOURS)
    else:
        try:
            hours = float(str(data.get("hours")).replace(",", "."))
        except (ValueError, OverflowError):
            raise ValueError("Nombre d'heures invalide")
    if not (0 < hours <= 1000):
        raise ValueError("Heures hors limites")

    raw_days = data.get("days_worked")
    if raw_days in (None, ""):
        days_worked = None
    else:
        try:
            days_worked = float(str(raw_days).replace(",", "."))
        except (ValueError, OverflowError):
            raise ValueError("Jours travaillés invalides")
        if not (0 < days_worked <= 366):
            raise ValueError("Jours travaillés : entre 0 et 366")
    try:
        start = date.fromisoformat(str(data.get("start_date")))
        end = date.fromisoformat(str(data.get("end_date")))
    except ValueError:
        raise ValueError("Dates invalides")
    if end < start:
        raise ValueError("La date de fin précède la date de début")
    # Un rattrapage sur le bulletin suivant peut exceptionnellement porter le net au-dessus du brut.
    # Le formulaire et la lecture du PDF l'indiquent sans bloquer l'enregistrement.
    gross, net = to_cents(data.get("gross")), to_cents(data.get("net"))
    return (employer, mission, hours, start.isoformat(), end.isoformat(),
            gross, net, comment, job_title, days_worked, annexe, cachets)


def doc_to_dict(r):
    return dict(id=r["id"], kind=r["kind"], name=r["original_name"], size=r["size"])


def row_to_dict(r, docs):
    return dict(id=r["id"], employer=r["employer"], mission=r["mission"],
                hours=r["hours"], start_date=r["start_date"], end_date=r["end_date"],
                gross=None if r["gross_cents"] is None else r["gross_cents"] / 100,
                net=None if r["net_cents"] is None else r["net_cents"] / 100,
                comment=r["comment"], job_title=r["job_title"],
                days_worked=r["days_worked"], annexe=r["annexe"],
                cachets=r["cachets"], documents=docs)


def user_dir(uid):
    d = UPLOAD_DIR / str(uid)
    d.mkdir(exist_ok=True, mode=0o700)
    return d


def remove_files(uid, stored_names):
    for n in stored_names:
        try:
            (UPLOAD_DIR / str(uid) / n).unlink()
        except FileNotFoundError:
            pass

AEM_TIMEOUT = 20        # secondes

def parse_pdf_isolated(data):
    """Lit un PDF importé (AEM ou bulletin de paie) dans un sous-processus : un PDF est un fichier non fiable."""
    try:
        proc = subprocess.run([sys.executable, str(BASE / "reader.py")], input=data, capture_output=True,
                              timeout=AEM_TIMEOUT, cwd=BASE, env=aem_env())
    except subprocess.TimeoutExpired:
        raise ValueError("La lecture de ce PDF prend trop de temps.")
    try:
        doc = json.loads(proc.stdout) if proc.returncode == 0 and len(proc.stdout) <= 20000 else None
    except ValueError:
        doc = None
    if doc is None or "error" in doc:
        app.logger.warning("Lecture de PDF impossible (code %s) : %s", proc.returncode,
                           proc.stderr.decode("utf-8", "replace")[-500:].strip())
    if doc is None:
        raise ValueError("Ce PDF est illisible.")
    if "error" in doc:
        raise ValueError(doc["error"])
    return doc

def contracts_for_matching(db, uid, kind):
    """Les contrats de l'utilisateur ; `docs` compte les documents de ce type déjà joints."""
    rows = db.execute(
        "SELECT c.id, c.employer, c.mission, c.comment, c.start_date, c.end_date, c.hours,"
        " c.gross_cents, c.net_cents, c.days_worked, c.cachets, c.annexe,"
        " (SELECT COUNT(*) FROM documents d WHERE d.contract_id = c.id AND d.kind = ?) AS docs"
        " FROM contracts c WHERE c.user_id = ?", (kind, uid)).fetchall()
    return [dict(r, gross=cents(r["gross_cents"]), net=cents(r["net_cents"])) for r in rows]

@app.get("/api/contracts")
@login_required
def list_contracts():
    db, uid = get_db(), session["uid"]
    docs = {}
    for d in db.execute("SELECT * FROM documents WHERE user_id=? ORDER BY id", (uid,)):
        docs.setdefault(d["contract_id"], []).append(doc_to_dict(d))
    rows = db.execute(
        "SELECT * FROM contracts WHERE user_id=? ORDER BY end_date DESC, id DESC",
        (uid,)).fetchall()
    return jsonify([row_to_dict(r, docs.get(r["id"], [])) for r in rows])


@app.post("/api/contracts")
@login_required
def add_contract():
    try:
        vals = parse_contract(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db = get_db()
    if db.execute("SELECT COUNT(*) FROM contracts WHERE user_id=?",
                  (session["uid"],)).fetchone()[0] >= MAX_CONTRACTS:
        return err(f"{MAX_CONTRACTS} contrats maximum par compte")
    cur = db.execute(
        "INSERT INTO contracts(user_id, employer, mission, hours, start_date, end_date,"
        " gross_cents, net_cents, comment, job_title, days_worked, annexe, cachets)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (session["uid"], *vals))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/contracts/<int:cid>")
@login_required
def edit_contract(cid):
    try:
        vals = parse_contract(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db = get_db()
    cur = db.execute(
        "UPDATE contracts SET employer=?, mission=?, hours=?, start_date=?, end_date=?,"
        " gross_cents=?, net_cents=?, comment=?, job_title=?, days_worked=?, annexe=?, cachets=?"
        " WHERE id=? AND user_id=?",
        (*vals, cid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)


@app.delete("/api/contracts/<int:cid>")
@login_required
def delete_contract(cid):
    db, uid = get_db(), session["uid"]
    stored = [r["stored_name"] for r in db.execute(
        "SELECT stored_name FROM documents WHERE contract_id=? AND user_id=?", (cid, uid))]
    cur = db.execute("DELETE FROM contracts WHERE id=? AND user_id=?", (cid, uid))
    db.commit()
    if not cur.rowcount:
        return err("Introuvable", 404)
    remove_files(uid, stored)
    return jsonify(ok=True)


@app.post("/api/contracts/<int:cid>/documents")
@login_required
def upload_document(cid):
    db, uid = get_db(), session["uid"]
    if not db.execute("SELECT 1 FROM contracts WHERE id=? AND user_id=?",
                      (cid, uid)).fetchone():
        return err("Contrat introuvable", 404)
    if hit(rate_key("upload", uid), MAX_UPLOADS_PER_WINDOW):
        return err("Trop d'envois de documents, réessaie dans 15 minutes", 429)
    kind = request.form.get("kind", "")
    f = request.files.get("file")
    if kind not in KINDS or not f:
        return err("Requête invalide")
    n = db.execute("SELECT COUNT(*) FROM documents WHERE contract_id=?", (cid,)).fetchone()[0]
    if n >= MAX_DOCS_PER_CONTRACT:
        return err(f"{MAX_DOCS_PER_CONTRACT} documents maximum par contrat")
    usage = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes"
                       " FROM documents WHERE user_id=?", (uid,)).fetchone()
    if usage["n"] >= MAX_DOCS_PER_USER:
        return err(f"{MAX_DOCS_PER_USER} documents maximum par compte")
    data = f.read(MAX_PDF + 1)
    if len(data) > MAX_PDF:
        return err("Fichier trop volumineux (10 Mo max)", 413)
    data = clean_pdf(data)
    if data is None:
        return err("Le fichier n'est pas un PDF valide")
    if usage["bytes"] + len(data) > MAX_STORAGE_PER_USER:
        return err(f"Stockage maximum atteint ({MAX_STORAGE_PER_USER // (1024 ** 3)} Go par compte)")
    name = secure_filename(f.filename or "") or "document.pdf"
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    stored = secrets.token_hex(16) + ".bin"
    (user_dir(uid) / stored).write_bytes(FERNET.encrypt(data))
    cur = db.execute(
        "INSERT INTO documents(user_id, contract_id, kind, original_name,"
        " stored_name, size, sha256) VALUES (?,?,?,?,?,?,?)",
        (uid, cid, kind, name[:150], stored, len(data), hashlib.sha256(data).hexdigest()))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.get("/api/documents/<int:did>")
@login_required
def download_document(did):
    uid = session["uid"]
    r = get_db().execute("SELECT * FROM documents WHERE id=? AND user_id=?",
                         (did, uid)).fetchone()
    if not r:
        return err("Introuvable", 404)
    try:
        data = FERNET.decrypt((UPLOAD_DIR / str(uid) / r["stored_name"]).read_bytes())
    except (FileNotFoundError, InvalidToken):
        return err("Fichier indisponible", 410)
    # affiché dans le viewer par défaut ; `?download=1` force le téléchargement
    return send_file(io.BytesIO(data), mimetype="application/pdf",
                     as_attachment=request.args.get("download") == "1", download_name=r["original_name"])

@app.delete("/api/documents/<int:did>")
@login_required
def delete_document(did):
    db, uid = get_db(), session["uid"]
    r = db.execute("SELECT stored_name FROM documents WHERE id=? AND user_id=?",
                   (did, uid)).fetchone()
    if not r:
        return err("Introuvable", 404)
    db.execute("DELETE FROM documents WHERE id=? AND user_id=?", (did, uid))
    db.commit()
    remove_files(uid, [r["stored_name"]])
    return jsonify(ok=True)

@app.post("/api/pdf/analyze")
@login_required
def analyze_pdf():
    uid = session["uid"]
    f = request.files.get("file")
    if not f:
        return err("Aucun fichier")
    data = f.read(MAX_PDF + 1)
    if len(data) > MAX_PDF:
        return err("Fichier trop volumineux (10 Mo max)", 413)
    data = clean_pdf(data)
    if data is None:
        return err("Le fichier n'est pas un PDF valide")
    if hit(f"pdf|{uid}", 120):       # un import en masse enchaîne les analyses
        return err("Trop d'analyses, réessaie dans 15 minutes", 429)
    try:
        doc = parse_pdf_isolated(data)
    except ValueError as e:
        return err(str(e), 422)
    # le nom de fichier de France Télévisions confirme (ou, à défaut de lecture, fournit) le n° de contrat
    hint = bulletin_hint if doc["document"] == "bulletin" else filename_hint
    resolve_contract_number(doc, hint(f.filename).get("contract_number"))
    doc["partial"] = partial_reason(doc)
    db = get_db()
    known = db.execute("SELECT contract_id FROM documents WHERE user_id=? AND sha256=?",
                       (uid, hashlib.sha256(data).hexdigest())).fetchone()
    if known:
        return jsonify(doc=doc, matches=[], already_attached=known["contract_id"])
    return jsonify(doc=doc, matches=match_contracts(doc, contracts_for_matching(db, uid, doc["document"])),
                   already_attached=None)

# ===========================================================================
# Droits ARE, virements et progression
# ===========================================================================

def add_year(d):
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        return d.replace(year=d.year + 1, day=28)


def overlap_ratio(s, e, start, end):
    """Part (0 à 1) de l'intervalle [s, e] qui tombe dans [start, end]."""
    return ((min(e, end) - max(s, start)).days + 1) / ((e - s).days + 1)


def current_right(db, uid, today=None):
    """Droit déjà commencé ; un droit futur ne masque pas le droit précédent."""
    today = today or date.today()
    return db.execute(
        "SELECT * FROM rights WHERE user_id=? AND start_date<=?"
        " ORDER BY start_date DESC, id DESC LIMIT 1",
        (uid, today.isoformat())).fetchone()


def right_dates(r):
    """(FCT, début d'indemnisation, date anniversaire saisie ou FCT + 12 mois)."""
    fct = date.fromisoformat(r["fct_date"])
    start = date.fromisoformat(r["start_date"])
    da = date.fromisoformat(r["anniversary_date"]) if r["anniversary_date"] else add_year(fct)
    return fct, start, da


def cents(v):
    return None if v is None else v / 100


def default_annexe(db, uid):
    return db.execute("SELECT default_annexe FROM users WHERE id=?", (uid,)).fetchone()[0]


def user_annexe(db, uid):
    """Annexe du droit en cours, à défaut l'annexe par défaut du compte."""
    r = current_right(db, uid)
    return r["annexe"] if r else default_annexe(db, uid)


def period_totals(db, uid, start, end):
    """Heures retenues sur [start, end] : travail au prorata des jours, plus formations plafonnées."""
    if start > end:
        return {"hours": 0.0, "training_hours": 0.0}
    work = 0.0
    for r in db.execute(
            "SELECT hours, start_date, end_date FROM contracts"
            " WHERE user_id=? AND end_date >= ? AND start_date <= ?",
            (uid, start.isoformat(), end.isoformat())):
        s, e = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        work += r["hours"] * overlap_ratio(s, e, start, end)

    training = 0.0      # formations non rémunérées par l'assurance chômage
    for t in db.execute(
            "SELECT hours, start_date, end_date FROM trainings"
            " WHERE user_id=? AND paid_by_are=0 AND end_date >= ? AND start_date <= ?",
            (uid, start.isoformat(), end.isoformat())):
        s, e = date.fromisoformat(t["start_date"]), date.fromisoformat(t["end_date"])
        training += t["hours"] * overlap_ratio(s, e, start, end)
    counted = min(training, TRAINING_CAP)

    return {"hours": round(work + counted, 2), "training_hours": round(counted, 2)}


def rights_history(db, uid, today=None):
    today = today or date.today()
    rows = db.execute("SELECT * FROM rights WHERE user_id=? ORDER BY start_date ASC, id ASC",
                      (uid,)).fetchall()
    current = current_right(db, uid, today)
    current_id = current["id"] if current else None
    out = []
    for i, r in enumerate(rows):
        fct, start, da = right_dates(r)
        end, early = da, False
        if i + 1 < len(rows):
            next_start = date.fromisoformat(rows[i + 1]["start_date"])
            if next_start <= today:     # un droit futur ne raccourcit pas encore le précédent
                cut = next_start - timedelta(days=1)
                if cut < da:
                    end, early = cut, True
        tot = period_totals(db, uid, fct - timedelta(days=364), fct)
        out.append({
            "id": r["id"], "annexe": r["annexe"], "opening_type": r["opening_type"],
            "fct_date": fct.isoformat(), "start_date": start.isoformat(),
            "anniversary_date": da.isoformat(), "anniversary_input": r["anniversary_date"],
            "end_date": end.isoformat(), "ended_early": early,
            "is_current": r["id"] == current_id,
            "aj_net": cents(r["aj_net_cents"]), "note": r["note"],
            "ref_hours": tot["hours"]})
    out.reverse()
    return out


def build_overview(db, uid):
    today = date.today()
    r = current_right(db, uid, today)
    if not r:
        return None
    fct, start, da = right_dates(r)
    days_left = (da - today).days
    status = "expired" if days_left < 0 else "soon" if days_left <= 15 else "active"
    win_start = fct + timedelta(days=1)
    total = period_totals(db, uid, win_start, da)
    done = period_totals(db, uid, win_start, min(da, today))
    needed = max(0.0, HOURS_TARGET - total["hours"])
    per_week = needed / (days_left / 7) if days_left > 0 and needed > 0 else None
    return {
        "right_id": r["id"], "annexe": r["annexe"], "opening_type": r["opening_type"],
        "fct_date": fct.isoformat(), "start_date": start.isoformat(),
        "anniversary_date": da.isoformat(),
        "anniversary_overridden": bool(r["anniversary_date"]),
        "exam_date": (da + timedelta(days=1)).isoformat(),
        "days_left": days_left, "status": status, "aj_net": cents(r["aj_net_cents"]),
        "projection": {
            "window_start": win_start.isoformat(), "window_end": da.isoformat(),
            "hours_total": total["hours"], "hours_done": done["hours"],
            "hours_planned": round(total["hours"] - done["hours"], 2),
            "hours_needed": round(needed, 1), "per_week": per_week,
            "target": HOURS_TARGET, "training_hours": total["training_hours"],
            "can_request_early": done["hours"] >= HOURS_TARGET and days_left > 0},
    }

def build_forecast(db, uid, today, floor, ceil, done_hours):
    """Prévisionnel : heures des contrats à venir et premier jour où les 507 h sont atteintes.

    floor : début de la fenêtre de comptage quand un droit existe (lendemain de la FCT), sinon None.
    ceil  : dernier jour pris en compte (date anniversaire du droit), sinon None.
    Retourne None s'il n'y a aucun contrat à venir.
    """
    last = db.execute("SELECT MAX(end_date) FROM contracts WHERE user_id=? AND end_date > ?",
                      (uid, today.isoformat())).fetchone()[0]
    if not last:
        return None
    horizon = date.fromisoformat(last)
    if ceil is not None:
        horizon = min(horizon, ceil)
    if horizon <= today:
        return None

    def window(day):        # les 507 h se comptent sur les 12 mois qui précèdent la fin de contrat
        start = day - timedelta(days=364)
        return max(start, floor) if floor else start

    planned = period_totals(db, uid, today + timedelta(days=1), horizon)["hours"]
    projected = period_totals(db, uid, window(horizon), horizon)["hours"]
    reach = None
    if done_hours < HOURS_TARGET:
        # le seuil ne peut être franchi qu'à la fin d'un contrat : on teste chacune de ces dates
        for (end,) in db.execute(
                "SELECT DISTINCT end_date FROM contracts"
                " WHERE user_id=? AND end_date > ? AND end_date <= ? ORDER BY end_date LIMIT 60",
                (uid, today.isoformat(), horizon.isoformat())):
            day = date.fromisoformat(end)
            if period_totals(db, uid, window(day), day)["hours"] >= HOURS_TARGET:
                reach = day
                break
        if reach is None and projected >= HOURS_TARGET:
            reach = horizon
    return {"horizon": horizon.isoformat(), "planned": planned, "projected": projected,
            "reach_date": reach.isoformat() if reach else None}

@app.get("/api/summary")
@login_required
def summary():
    db, uid = get_db(), session["uid"]
    today = date.today()
    start, mode, ceil = today - timedelta(days=364), "rolling", None
    fct_date = da_iso = None
    r = current_right(db, uid)
    if r:
        fct, _, da = right_dates(r)
        fct_date, da_iso = fct.isoformat(), da.isoformat()
        if fct + timedelta(days=1) > start:
            start, mode, ceil = fct + timedelta(days=1), "since_fct", da
    t = period_totals(db, uid, start, today)
    forecast = build_forecast(db, uid, today, start if mode == "since_fct" else None, ceil, t["hours"])
    return jsonify(hours=t["hours"], target=HOURS_TARGET,
                   training_hours=t["training_hours"],
                   window_start=start.isoformat(), window_end=today.isoformat(),
                   mode=mode, fct_date=fct_date, anniversary_date=da_iso,
                   annexe=user_annexe(db, uid), default_annexe=default_annexe(db, uid),
                   forecast=forecast)


def parse_rights(d):
    if not isinstance(d, dict):
        raise ValueError("Données invalides")

    def dt(key, required=False):
        v = d.get(key)
        if v in (None, ""):
            if required:
                raise ValueError("Date de fin de contrat (FCT) requise")
            return None
        try:
            return date.fromisoformat(str(v))
        except ValueError:
            raise ValueError(f"Date invalide : {key}")

    try:
        annexe = int(d.get("annexe"))
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Annexe invalide")
    if annexe not in (8, 10):
        raise ValueError("Annexe invalide")
    opening = str(d.get("opening_type") or "renewal")
    if opening not in OPENING_TYPES:
        raise ValueError("Type d'ouverture invalide")
    fct = dt("fct_date", True)
    start = dt("start_date") or fct + timedelta(days=1)
    da = dt("anniversary_date")
    if start <= fct:
        raise ValueError("Le début d'indemnisation doit suivre la fin de contrat")
    if da and da <= start:
        raise ValueError("La date anniversaire doit suivre le début d'indemnisation")
    if not da and start >= add_year(fct):
        raise ValueError("Le début doit précéder la date anniversaire par défaut (FCT + 1 an)")
    ajn = to_cents(d.get("aj_net"))
    if ajn is not None and not (0 < ajn <= 50000):
        raise ValueError("AJ hors limites (0 à 500 €)")
    note = str(d.get("note") or "").strip()
    if len(note) > 200:
        raise ValueError("Note : 200 caractères max")
    return (annexe, fct.isoformat(), start.isoformat(),
            da.isoformat() if da else None, ajn, opening, note)


RIGHT_INSERT = ("INSERT INTO rights(user_id, annexe, fct_date, start_date, anniversary_date,"
                " aj_net_cents, opening_type, note) VALUES (?,?,?,?,?,?,?,?)")


def parse_payment(d):
    if not isinstance(d, dict):
        raise ValueError("Données invalides")
    try:
        paid_on = date.fromisoformat(str(d.get("paid_on")))
    except ValueError:
        raise ValueError("Date du virement invalide")
    amount = to_cents(d.get("amount"))
    if amount is None or not (0 < amount <= 1_000_000):
        raise ValueError("Montant invalide (0 à 10 000 €)")
    month = str(d.get("month_covered") or "").strip()
    if not month:      # par défaut : le mois précédant le virement
        month = (paid_on.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    elif not MONTH_RE.match(month):
        raise ValueError("Mois concerné invalide (format AAAA-MM)")
    days = d.get("days_paid")
    if days in (None, ""):
        days = None
    else:
        try:
            days = int(days)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Nombre de jours invalide")
        if not 0 <= days <= 31:
            raise ValueError("Jours indemnisés : 0 à 31")
    note = str(d.get("note") or "").strip()
    if len(note) > 200:
        raise ValueError("Note : 200 caractères max")
    return (paid_on.isoformat(), month, amount, days, note)


PAYMENT_INSERT = ("INSERT INTO payments(user_id, paid_on, month_covered, amount_cents,"
                  " days_paid, note) VALUES (?,?,?,?,?,?)")


def payments_list(db, uid):
    return [{"id": r["id"], "paid_on": r["paid_on"], "month_covered": r["month_covered"],
             "amount": r["amount_cents"] / 100, "days_paid": r["days_paid"], "note": r["note"]}
            for r in db.execute("SELECT * FROM payments WHERE user_id=?"
                                " ORDER BY paid_on DESC, id DESC", (uid,))]


def payments_totals(db, uid, right_start):
    today = date.today()
    q = "SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE user_id=? AND paid_on > ? AND paid_on <= ?"
    last12 = db.execute(q, (uid, (today - timedelta(days=365)).isoformat(),
                            today.isoformat())).fetchone()[0]
    since = None
    if right_start:
        since = db.execute(
            "SELECT COALESCE(SUM(amount_cents),0) FROM payments WHERE user_id=? AND paid_on >= ?",
            (uid, right_start)).fetchone()[0] / 100
    return {"last12": last12 / 100, "since_right": since}


@app.get("/api/intermittence")
@login_required
def get_intermittence():
    db, uid = get_db(), session["uid"]
    ov = build_overview(db, uid)
    return jsonify(overview=ov, rights=rights_history(db, uid),
                   payments=payments_list(db, uid),
                   totals=payments_totals(db, uid, ov["start_date"] if ov else None))


@app.post("/api/rights")
@login_required
def add_right():
    try:
        vals = parse_rights(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db, uid = get_db(), session["uid"]
    if db.execute("SELECT COUNT(*) FROM rights WHERE user_id=?", (uid,)).fetchone()[0] >= MAX_RIGHTS:
        return err(f"{MAX_RIGHTS} droits maximum")
    cur = db.execute(RIGHT_INSERT, (uid, *vals))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/rights/<int:rid>")
@login_required
def edit_right(rid):
    try:
        vals = parse_rights(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db = get_db()
    cur = db.execute(
        "UPDATE rights SET annexe=?, fct_date=?, start_date=?, anniversary_date=?,"
        " aj_net_cents=?, opening_type=?, note=? WHERE id=? AND user_id=?",
        (*vals, rid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)


@app.delete("/api/rights/<int:rid>")
@login_required
def delete_right(rid):
    db = get_db()
    cur = db.execute("DELETE FROM rights WHERE id=? AND user_id=?", (rid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)


@app.post("/api/payments")
@login_required
def add_payment():
    try:
        vals = parse_payment(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db, uid = get_db(), session["uid"]
    if db.execute("SELECT COUNT(*) FROM payments WHERE user_id=?", (uid,)).fetchone()[0] >= MAX_PAYMENTS:
        return err(f"{MAX_PAYMENTS} virements maximum")
    cur = db.execute(PAYMENT_INSERT, (uid, *vals))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/payments/<int:pid>")
@login_required
def edit_payment(pid):
    try:
        vals = parse_payment(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db = get_db()
    cur = db.execute(
        "UPDATE payments SET paid_on=?, month_covered=?, amount_cents=?, days_paid=?, note=?"
        " WHERE id=? AND user_id=?", (*vals, pid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)


@app.delete("/api/payments/<int:pid>")
@login_required
def delete_payment(pid):
    db = get_db()
    cur = db.execute("DELETE FROM payments WHERE id=? AND user_id=?", (pid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)

# ===========================================================================
# Formations
# ===========================================================================

def parse_training(d):
    if not isinstance(d, dict):
        raise ValueError("Données invalides")
    title = " ".join(str(d.get("title", "")).split())
    provider = " ".join(str(d.get("provider", "") or "").split())
    if not title or len(title) > 160:
        raise ValueError("Intitulé requis (160 caractères max)")
    if len(provider) > 120:
        raise ValueError("Organisme : 120 caractères max")
    try:
        hours = float(str(d.get("hours")).replace(",", "."))
    except (ValueError, OverflowError):
        raise ValueError("Nombre d'heures invalide")
    if not (0 < hours <= 1000):
        raise ValueError("Heures hors limites")
    try:
        start = date.fromisoformat(str(d.get("start_date")))
        end = date.fromisoformat(str(d.get("end_date")))
    except ValueError:
        raise ValueError("Dates invalides")
    if end < start:
        raise ValueError("La date de fin précède la date de début")
    paid = 1 if d.get("paid_by_are") in (True, 1, "1", "true", "on") else 0
    return (title, provider, hours, start.isoformat(), end.isoformat(), paid)


TRAINING_INSERT = ("INSERT INTO trainings(user_id, title, provider, hours, start_date,"
                   " end_date, paid_by_are) VALUES (?,?,?,?,?,?,?)")


def trainings_list(db, uid):
    return [{"id": r["id"], "title": r["title"], "provider": r["provider"],
             "hours": r["hours"], "start_date": r["start_date"], "end_date": r["end_date"],
             "paid_by_are": bool(r["paid_by_are"])}
            for r in db.execute("SELECT * FROM trainings WHERE user_id=?"
                                " ORDER BY end_date DESC, id DESC", (uid,))]


@app.get("/api/trainings")
@login_required
def list_trainings():
    return jsonify(trainings=trainings_list(get_db(), session["uid"]), cap=TRAINING_CAP)


@app.post("/api/trainings")
@login_required
def add_training():
    try:
        vals = parse_training(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db, uid = get_db(), session["uid"]
    if db.execute("SELECT COUNT(*) FROM trainings WHERE user_id=?", (uid,)).fetchone()[0] >= MAX_TRAININGS:
        return err(f"{MAX_TRAININGS} formations maximum")
    cur = db.execute(TRAINING_INSERT, (uid, *vals))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/trainings/<int:tid>")
@login_required
def edit_training(tid):
    try:
        vals = parse_training(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db = get_db()
    cur = db.execute(
        "UPDATE trainings SET title=?, provider=?, hours=?, start_date=?, end_date=?,"
        " paid_by_are=? WHERE id=? AND user_id=?", (*vals, tid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)


@app.delete("/api/trainings/<int:tid>")
@login_required
def delete_training(tid):
    db = get_db()
    cur = db.execute("DELETE FROM trainings WHERE id=? AND user_id=?", (tid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)

# ===========================================================================
# Plafonds annuels de jours travaillés
# ===========================================================================

def fold_text(s):
    s = unicodedata.normalize("NFD", str(s or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower().strip()


def contract_days(hours, days_worked, cachets=None):
    """Jours d'un contrat : valeur saisie, sinon un jour par cachet, sinon heures / 8."""
    if days_worked is not None:
        return float(days_worked)
    if cachets:
        return float(cachets)
    return hours / HOURS_PER_DAY


def limit_usage(db, uid, rule, year, today):
    y0, y1 = date(year, 1, 1), date(year, 12, 31)
    match = fold_text(rule["employer_match"])
    done = planned = 0.0
    rows = db.execute(
        "SELECT employer, hours, start_date, end_date, days_worked, cachets FROM contracts"
        " WHERE user_id=? AND end_date >= ? AND start_date <= ?",
        (uid, y0.isoformat(), y1.isoformat()))
    for r in rows:
        if match not in fold_text(r["employer"]):
            continue
        s, e = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        days = contract_days(r["hours"], r["days_worked"], r["cachets"])
        span = (e - s).days + 1
        lo, hi = max(s, y0), min(e, y1)
        in_year = (hi - lo).days + 1
        cut = min(hi, today)
        past = (cut - lo).days + 1 if cut >= lo else 0
        done += days * past / span          # répartition au prorata des jours du contrat
        planned += days * (in_year - past) / span
    total = done + planned
    remaining = rule["max_days"] - total
    per_week = None
    if year == today.year and remaining > 0:
        days_left = (y1 - today).days
        if days_left > 0:
            per_week = round(remaining / (days_left / 7), 1)
    return {
        "id": rule["id"], "label": rule["label"], "employer_match": rule["employer_match"],
        "max_days": rule["max_days"], "done": round(done, 1), "planned": round(planned, 1),
        "total": round(total, 1), "remaining": round(remaining, 1),
        "over": round(total, 1) > rule["max_days"], "per_week": per_week,
    }


def parse_limit(d):
    if not isinstance(d, dict):
        raise ValueError("Données invalides")
    label = " ".join(str(d.get("label", "")).split())
    match = " ".join(str(d.get("employer_match", "")).split())
    if not label or len(label) > 60:
        raise ValueError("Nom requis (60 caractères max)")
    if not match or len(match) > 80:
        raise ValueError("Texte de l'employeur requis (80 caractères max)")
    try:
        max_days = int(d.get("max_days") or 80)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Nombre de jours invalide")
    if not 1 <= max_days <= 366:
        raise ValueError("Jours maximum : de 1 à 366")
    return (label, match, max_days)


@app.get("/api/limits")
@login_required
def list_limits():
    db, uid = get_db(), session["uid"]
    today = date.today()
    try:
        year = int(request.args.get("year", today.year))
    except ValueError:
        year = today.year
    year = min(max(year, 2000), 2100)
    rules = db.execute("SELECT * FROM day_limits WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    return jsonify(year=year, rules=[limit_usage(db, uid, r, year, today) for r in rules])


@app.post("/api/limits")
@login_required
def add_limit():
    try:
        vals = parse_limit(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db, uid = get_db(), session["uid"]
    if db.execute("SELECT COUNT(*) FROM day_limits WHERE user_id=?", (uid,)).fetchone()[0] >= MAX_LIMITS:
        return err(f"{MAX_LIMITS} plafonds maximum")
    cur = db.execute("INSERT INTO day_limits(user_id, label, employer_match, max_days)"
                     " VALUES (?,?,?,?)", (uid, *vals))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.put("/api/limits/<int:lid>")
@login_required
def edit_limit(lid):
    try:
        vals = parse_limit(request.get_json(silent=True))
    except ValueError as e:
        return err(str(e))
    db = get_db()
    cur = db.execute("UPDATE day_limits SET label=?, employer_match=?, max_days=?"
                     " WHERE id=? AND user_id=?", (*vals, lid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)


@app.delete("/api/limits/<int:lid>")
@login_required
def delete_limit(lid):
    db = get_db()
    cur = db.execute("DELETE FROM day_limits WHERE id=? AND user_id=?", (lid, session["uid"]))
    db.commit()
    return jsonify(ok=True) if cur.rowcount else err("Introuvable", 404)

# ===========================================================================
# Statistiques et calendrier
# ===========================================================================

def add_months(d, n):
    m = d.year * 12 + d.month - 1 + n
    return date(m // 12, m % 12 + 1, 1)


def month_list(first, last):
    out, d = [], first
    while d <= last:
        out.append(d.strftime("%Y-%m"))
        d = add_months(d, 1)
    return out


def spread(s, e, value, since=None, until=None):
    """Répartit une valeur au prorata des jours du contrat, par mois."""
    total = (e - s).days + 1
    out = defaultdict(float)
    d = s
    while d <= e:
        if until is not None and d > until:
            break
        nxt = add_months(d, 1)
        a = max(d, since) if since else d
        b = min(e, nxt - timedelta(days=1))
        if until is not None:
            b = min(b, until)
        if b >= a:
            out[d.strftime("%Y-%m")] += value * ((b - a).days + 1) / total
        d = nxt
    return out


def summarize(items):
    if not items:
        return None
    best = max(items, key=lambda x: x[1])
    vals = [v for _, v in items]
    return {"best_month": best[0], "best": round(best[1], 2),
            "mean": round(statistics.fmean(vals), 2),
            "median": round(statistics.median(vals), 2)}


def period_bounds(db, uid, key, today):
    """Retourne (premier mois, dernier mois, jour de départ exact, jour de départ des virements)."""
    cur = today.replace(day=1)
    if key == "year":
        return date(today.year, 1, 1), cur, None, None
    if key == "prev_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 1), None, None
    if key == "right":
        r = current_right(db, uid)
        if r:
            fct, start, _ = right_dates(r)
            since = fct + timedelta(days=1)    # même base que la page Intermittence
            return min(since.replace(day=1), cur), cur, since, start
    if key == "all":
        c = db.execute("SELECT MIN(start_date) FROM contracts WHERE user_id=?", (uid,)).fetchone()[0]
        p = db.execute("SELECT MIN(month_covered) FROM payments WHERE user_id=?", (uid,)).fetchone()[0]
        cands = []
        if c:
            cands.append(date.fromisoformat(c).replace(day=1))
        if p:
            cands.append(date.fromisoformat(p + "-01"))
        if cands:
            return min(min(cands), cur), cur, None, None
    return add_months(cur, -11), cur, None, None


def bucket(store, key, name):
    return store.setdefault(key, {"name": name, "hours": 0.0, "net": 0.0, "contracts": 0})


def ranked(store):
    return sorted(({**v, "hours": round(v["hours"], 1), "net": round(v["net"], 2)}
                   for v in store.values()), key=lambda v: -v["hours"])


def build_stats(db, uid, key):
    if key not in PERIODS:
        key = "12m"
    today = date.today()
    first, last, since, pay_since = period_bounds(db, uid, key, today)
    lower = since or first
    months = month_list(first, last)
    mset, cur_key, first_key = set(months), today.strftime("%Y-%m"), first.strftime("%Y-%m")
    range_end = add_months(last, 1) - timedelta(days=1)
    partial_first = since is not None and since.day != 1

    hours, salary, are = defaultdict(float), defaultdict(float), defaultdict(float)
    emp, jobs, no_net = {}, {}, 0
    rows = db.execute(
        "SELECT employer, job_title, hours, start_date, end_date, net_cents FROM contracts"
        " WHERE user_id=? AND end_date >= ? AND start_date <= ?",
        (uid, lower.isoformat(), range_end.isoformat()))
    for r in rows:
        s, e = date.fromisoformat(r["start_date"]), date.fromisoformat(r["end_date"])
        h_in = {m: v for m, v in spread(s, e, r["hours"], since, today).items() if m in mset}
        if not h_in:
            continue
        job = " ".join((r["job_title"] or "").split())
        targets = (
            bucket(emp, " ".join(r["employer"].lower().split()), r["employer"]),
            bucket(jobs, job.lower(), job or "Non renseigné"),
        )
        for t in targets:
            t["contracts"] += 1
        for m, v in h_in.items():
            hours[m] += v
            for t in targets:
                t["hours"] += v
        if r["net_cents"] is None:
            no_net += 1
        else:
            for m, v in spread(s, e, r["net_cents"] / 100, since, today).items():
                if m in mset:
                    salary[m] += v
                    for t in targets:
                        t["net"] += v
    pay_floor = pay_since.isoformat() if pay_since else None
    for p in db.execute("SELECT month_covered, paid_on, amount_cents FROM payments WHERE user_id=?", (uid,)):
        if p["month_covered"] in mset and (pay_floor is None or p["paid_on"] >= pay_floor):
            are[p["month_covered"]] += p["amount_cents"] / 100

    series = [{
        "month": m, "hours": round(hours[m], 1), "salary": round(salary[m], 2),
        "are": round(are[m], 2), "total": round(salary[m] + are[m], 2),
        "complete": m < cur_key and not (partial_first and m == first_key),
    } for m in months]
    done = [x for x in series if x["complete"]]
    end_day = min(today, range_end)
    days = (end_day - lower).days + 1
    total_hours = sum(x["hours"] for x in series)

    return {
        "period": {"key": key, "label": PERIODS[key],
                   "first": lower.isoformat(), "last": end_day.isoformat()},
        "series": series,
        "hours_total": round(total_hours, 1),
        "hours_per_week": round(total_hours / (days / 7), 1) if days > 0 else None,
        "hours_stats": summarize([(x["month"], x["hours"]) for x in done]),
        "income": {k: summarize([(x["month"], x[k]) for x in done])
                   for k in ("salary", "are", "total")},
        "employers": ranked(emp), "jobs": ranked(jobs),
        "no_net": no_net, "annexe": user_annexe(db, uid),
    }


@app.get("/api/stats")
@login_required
def get_stats():
    return jsonify(build_stats(get_db(), session["uid"], request.args.get("period", "12m")))


def build_events(db, uid):
    """Contrats, virements et repères des droits du calendrier (indépendants de la période)."""
    events = {
        "contracts": [
            {"s": r["start_date"], "e": r["end_date"], "h": r["hours"],
             "emp": r["employer"], "mission": r["mission"]}
            for r in db.execute(
                "SELECT employer, mission, hours, start_date, end_date"
                " FROM contracts WHERE user_id=?", (uid,))],
        "payments": [
            {"d": p["paid_on"], "a": p["amount"], "m": p["month_covered"]}
            for p in payments_list(db, uid)],
        "rights": [],
    }
    for r in rights_history(db, uid):
        events["rights"] += [
            {"kind": "fct", "d": r["fct_date"]},
            {"kind": "start", "d": r["start_date"]},
            {"kind": "anniv", "d": r["anniversary_date"], "early": r["ended_early"]}]
        if r["ended_early"]:
            events["rights"].append({"kind": "end", "d": r["end_date"]})
    return events


@app.get("/api/calendar")
@login_required
def get_calendar():
    return jsonify(build_events(get_db(), session["uid"]))

# ===========================================================================
# Développement et lancement
# ===========================================================================

if os.environ.get("DEV") == "1":
    @app.get("/dev/mail")
    def mail_preview():
        ctx = action_mail_context(
            "Aperçu", heading="Confirme ton adresse e-mail",
            intro="Bienvenue sur 507h ! Confirme ton adresse pour finaliser ton inscription.",
            button="Confirmer mon adresse", link=f"{base_url()}/verify#token=exemple",
            expires="Ce lien est valable 48 heures.",
            outro="Si tu n'as pas créé de compte sur 507h, tu peux ignorer ce message.",
            preheader="Un clic pour confirmer ton adresse e-mail.")
        if request.args.get("text"):
            return Response(render_template("mail/action.txt", **ctx), mimetype="text/plain")
        return render_template("mail/action.html", **ctx)


if __name__ == "__main__":
    dev = os.environ.get("DEV") == "1"
    host = os.environ.get("HOST", "127.0.0.1")
    # Le débogueur interactif de Werkzeug exécute du code : jamais accessible depuis le réseau
    app.run(host=host, port=5007, debug=dev, use_debugger=dev and host in ("127.0.0.1", "localhost"))