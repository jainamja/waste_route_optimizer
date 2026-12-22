import os
import math
import json
import threading
from concurrent.futures import ThreadPoolExecutor
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
import re
import pandas as pd
from werkzeug.utils import secure_filename
from flask import Flask, request, render_template, redirect, url_for, jsonify, send_file, flash, make_response, send_from_directory
from werkzeug.exceptions import HTTPException
from docx import Document
from aco_vrp import ACO_VRP
import requests
from requests.adapters import HTTPAdapter
from functools import lru_cache
import time
import datetime
import uuid
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.exc import IntegrityError
from flask_cors import CORS


_firebase_token_cache = {"token": None, "expires": 0}
_firebase_token_lock = threading.Lock()
_firebase_admin_backoff_until = 0.0
_firebase_session_lock = threading.Lock()
_firebase_http_session = None
_firebase_mirror_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="fb-mirror")
_fb_sync_throttle_lock = threading.Lock()
_last_fb_route_sync_ts = 0.0


def _get_firebase_http_session():
    global _firebase_http_session
    if _firebase_http_session is None:
        with _firebase_session_lock:
            if _firebase_http_session is None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                sess.headers.update({"Connection": "keep-alive"})
                _firebase_http_session = sess
    return _firebase_http_session


def _fb_http_get(url, **kwargs):
    if app.config.get('TESTING'):
        return requests.get(url, **kwargs)
    return _get_firebase_http_session().get(url, **kwargs)


def _fb_http_patch(url, **kwargs):
    if app.config.get('TESTING'):
        return requests.patch(url, **kwargs)
    return _get_firebase_http_session().patch(url, **kwargs)


def _fb_http_post(url, **kwargs):
    if app.config.get('TESTING'):
        return requests.post(url, **kwargs)
    return _get_firebase_http_session().post(url, **kwargs)


def _fb_http_delete(url, **kwargs):
    if app.config.get('TESTING'):
        return requests.delete(url, **kwargs)
    return _get_firebase_http_session().delete(url, **kwargs)


def get_firebase_token():
    global _firebase_token_cache, _firebase_admin_backoff_until
    now = time.time()
    if _firebase_token_cache["token"] and now < _firebase_token_cache["expires"]:
        return _firebase_token_cache["token"]

    with _firebase_token_lock:
        now = time.time()
        if _firebase_token_cache["token"] and now < _firebase_token_cache["expires"]:
            return _firebase_token_cache["token"]

        # Attempt 1: Authenticate via Firebase Admin SDK (skip repeated failing OAuth/custom-token calls during backoff)
        admin_app = get_firebase_admin_app()
        if admin_app and now >= _firebase_admin_backoff_until:
            # Step 1a: Native Google OAuth2 access token for the service account.
            try:
                cred = admin_app.credential
                if hasattr(cred, 'get_access_token'):
                    token_info = cred.get_access_token()
                    if token_info and token_info.access_token:
                        _firebase_token_cache["token"] = token_info.access_token
                        exp = getattr(token_info, 'expiry', None)
                        if isinstance(exp, (int, float)):
                            _firebase_token_cache["expires"] = exp
                        elif hasattr(exp, 'timestamp'):
                            _firebase_token_cache["expires"] = exp.timestamp()
                        else:
                            _firebase_token_cache["expires"] = now + 3000
                        return _firebase_token_cache["token"]
            except Exception as e:
                try:
                    app.logger.warning(f"Firebase Admin OAuth2 access token fetch failed: {e}")
                except Exception:
                    pass

            # Step 1b: Fallback to custom token exchange via Identity Toolkit
            try:
                from firebase_admin import auth as fb_auth
                token_bytes = fb_auth.create_custom_token(
                    "server_admin",
                    developer_claims={"role": "ADMIN", "admin_id": "0"},
                    app=admin_app
                )
                custom_token = token_bytes.decode('utf-8') if isinstance(token_bytes, bytes) else token_bytes

                API_KEY = os.environ.get('FIREBASE_API_KEY', 'AIzaSyAhLnjh0gRa2pf29G90zr-6AMcjLjbQpPg')
                auth_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signInWithCustomToken?key={API_KEY}"
                auth_res = _fb_http_post(auth_url, json={"token": custom_token, "returnSecureToken": True}, timeout=4)
                if auth_res.status_code == 200:
                    _firebase_token_cache["token"] = auth_res.json().get('idToken')
                    _firebase_token_cache["expires"] = time.time() + 3000
                    return _firebase_token_cache["token"]
                else:
                    _firebase_admin_backoff_until = time.time() + 300
                    try:
                        app.logger.warning(f"Failed to exchange admin custom token: {auth_res.status_code} {auth_res.text}")
                    except Exception:
                        pass
            except Exception as e:
                _firebase_admin_backoff_until = time.time() + 300
                try:
                    app.logger.warning(f"Firebase Admin token minting failed in get_firebase_token: {e}")
                except Exception:
                    pass

        # Attempt 2: Fallback to anonymous auth only if Admin SDK credentials are not yet configured
        API_KEY = os.environ.get('FIREBASE_API_KEY', 'AIzaSyAhLnjh0gRa2pf29G90zr-6AMcjLjbQpPg')
        auth_url = f"https://identitytoolkit.googleapis.com/v1/accounts:signUp?key={API_KEY}"
        try:
            auth_res = _fb_http_post(auth_url, json={"returnSecureToken": True}, timeout=4)
            if auth_res.status_code == 200:
                _firebase_token_cache["token"] = auth_res.json().get('idToken')
                _firebase_token_cache["expires"] = time.time() + 3000
                return _firebase_token_cache["token"]
        except Exception:
            pass
    return None

def get_firebase_auth_param(token=None):
    tok = token or get_firebase_token()
    if not tok:
        return ""
    if tok.startswith("ya29.") or not tok.startswith("eyJ"):
        return f"access_token={tok}"
    return f"auth={tok}"

def append_firebase_auth(url, token=None):
    tok = token or get_firebase_token()
    if not tok:
        return url
    param = f"access_token={tok}" if (tok.startswith("ya29.") or not tok.startswith("eyJ")) else f"auth={tok}"
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}{param}"


DEFAULT_PRODUCTION_FIREBASE_RTDB_URL = "https://wasteroutelive-default-rtdb.firebaseio.com"


def get_firebase_rtdb_url(env=None):
    """Resolve the Firebase RTDB base URL, honoring local emulator and explicit URL overrides."""
    from urllib.parse import urlparse
    env = os.environ if env is None else env

    emu_host = (env.get('FIREBASE_DATABASE_EMULATOR_HOST') or '').strip()
    if emu_host:
        raw = emu_host if '://' in emu_host else f'http://{emu_host}'
        parsed = urlparse(raw)
        if parsed.scheme != 'http' or not parsed.hostname or parsed.port is None or parsed.path not in ('', '/') or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("Invalid FIREBASE_DATABASE_EMULATOR_HOST configuration")
        if parsed.hostname.lower() not in ('127.0.0.1', 'localhost', '::1'):
            raise ValueError("Invalid FIREBASE_DATABASE_EMULATOR_HOST: non-loopback host rejected")
        host_fmt = f"[{parsed.hostname}]" if ':' in parsed.hostname else parsed.hostname
        return f"http://{host_fmt}:{parsed.port}"

    explicit_url = (env.get('FIREBASE_RTDB_URL') or '').strip()
    if explicit_url:
        parsed = urlparse(explicit_url)
        is_loopback = (parsed.hostname or '').lower() in ('127.0.0.1', 'localhost', '::1')
        valid_scheme = parsed.scheme == 'https' or (parsed.scheme == 'http' and is_loopback)
        if not valid_scheme or not parsed.netloc or not parsed.hostname or parsed.path not in ('', '/') or parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("Invalid FIREBASE_RTDB_URL configuration")
        return explicit_url.rstrip('/')

    return DEFAULT_PRODUCTION_FIREBASE_RTDB_URL

app = Flask(__name__)

@app.route('/healthz')
def healthz():
    return jsonify({'status': 'ok'}), 200

@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'logo.jpg', mimetype='image/jpeg')

@app.errorhandler(Exception)
def handle_exception(e):
    try:
        db.session.rollback()
    except Exception:
        pass
    if isinstance(e, HTTPException):
        return e
    import traceback
    app.logger.error(f"Unhandled exception: {e}\n{traceback.format_exc()}")
    if app.debug or app.testing:
        return jsonify({'error': str(e), 'traceback': traceback.format_exc()}), 500
    return jsonify({'error': 'An internal server error occurred. Please contact the administrator.'}), 500



DEFAULT_TRUSTED_CORS_ORIGINS = (
    'https://waste-route-optimizer-190z.onrender.com',
    'capacitor://localhost',
    'https://localhost',
    'http://localhost',
)
_LOCALHOST_DEV_CORS_REGEX = r'^https?://(localhost|127\.0\.0\.1)(:\d+)?$'


def _normalize_cors_origin(raw_origin):
    """Validate and normalize an explicit CORS origin; reject '*', paths, queries, and malformed origins."""
    if not isinstance(raw_origin, str):
        return None
    s = raw_origin.strip()
    if not s or s == '*' or '*' in s:
        return None
    try:
        from urllib.parse import urlsplit
        parts = urlsplit(s)
        scheme = (parts.scheme or '').lower()
        hostname = (parts.hostname or '').lower()
        port = parts.port
        if scheme not in ('http', 'https', 'capacitor') or not parts.netloc or not hostname:
            return None
        if parts.path not in ('', '/') or parts.query or parts.fragment or parts.username is not None or parts.password is not None:
            return None
        if parts.path == '/' and not s.endswith(parts.netloc):
            return None
        host = f'[{hostname}]' if ':' in hostname and not hostname.startswith('[') else hostname
        netloc = f'{host}:{port}' if port is not None else host
        return f'{scheme}://{netloc}'
    except Exception:
        return None


def resolve_cors_allowed_origins(env=None):
    """Build explicit Flask-Cors origin allowlist from trusted defaults and optional env configuration."""
    env = os.environ if env is None else env
    origins = list(DEFAULT_TRUSTED_CORS_ORIGINS)
    seen = set(origins)

    raw_extra = (env.get('CORS_ALLOWED_ORIGINS') or '').strip()
    if raw_extra:
        for item in raw_extra.split(','):
            norm = _normalize_cors_origin(item)
            if norm and norm not in seen:
                origins.append(norm)
                seen.add(norm)

    dev_flag = (env.get('CORS_ALLOW_LOCALHOST_DEV') or '').strip().lower()
    if dev_flag in ('1', 'true', 'yes', 'on'):
        origins.append(re.compile(_LOCALHOST_DEV_CORS_REGEX))

    return origins


CORS(
    app,
    origins=resolve_cors_allowed_origins(),
    supports_credentials=False,
    allow_headers=[
        'Authorization',
        'Content-Type',
        'X-CSRF-Token',
        'X-CSRFToken',
        'X-XSRF-TOKEN',
        'X-Admin-Token',
        'X-Driver-Token',
    ],
    methods=['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
)
app.config['UPLOAD_FOLDER'] = 'uploads'
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16 MB upload limit

# Automatically use PostgreSQL if DATABASE_URL is set, otherwise detect persistent disk /var/data or fall back to local SQLite
database_url = os.environ.get('DATABASE_URL')
if not database_url and os.path.exists('/var/data'):
    database_url = 'sqlite:////var/data/routes.db'
if database_url:
    if database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql+psycopg2://', 1)
    elif database_url.startswith('postgresql://'):
        database_url = database_url.replace('postgresql://', 'postgresql+psycopg2://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url or 'sqlite:///routes.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
engine_options = {
    "pool_pre_ping": True,   # check a pooled connection is alive before using it; replace it if dead
    "pool_recycle": 280,     # recycle connections before Render's idle timeout closes them
}
if 'sqlite' in (database_url or 'sqlite:///routes.db'):
    engine_options["connect_args"] = {"timeout": 30}
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = engine_options

db = SQLAlchemy(app)

from sqlalchemy import event
from sqlalchemy.engine import Engine

@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    try:
        import sqlite3
        if isinstance(dbapi_connection, sqlite3.Connection):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
    except Exception:
        pass


import secrets as _secrets
import hmac as _hmac

_WEAK_SECRET_LITERALS = frozenset({
    'replace_with_a_secure_random_64_character_hex_string',
    'secret',
    'dev',
    'development',
    'changeme',
    'change-me',
    'password',
    'default',
    'test',
    'testing',
    'trashtrekyx',
    'your-secret-key',
    'supersecret',
})


def is_production_runtime(env=None, is_testing=None):
    """Return True when running in production (Render, non-SQLite DB, or production env flags)."""
    env = os.environ if env is None else env
    testing = bool(
        is_testing
        or env.get('PYTEST_CURRENT_TEST')
        or str(env.get('FLASK_TESTING', '')).lower() in ('1', 'true', 'yes')
    )
    if testing:
        return False
    db_url = (env.get('DATABASE_URL') or '').strip().lower()
    has_non_sqlite_db = bool(db_url and not db_url.startswith('sqlite:'))
    return bool(
        env.get('RENDER')
        or has_non_sqlite_db
        or str(env.get('FLASK_ENV', '')).strip().lower() == 'production'
        or str(env.get('ENV', '')).strip().lower() == 'production'
    )


def validate_production_secret_key(secret_value):
    """Validate that a production SECRET_KEY is non-placeholder, >= 32 chars, and has >= 8 unique chars."""
    if not isinstance(secret_value, str):
        return False
    cleaned = secret_value.strip()
    if len(cleaned) < 32:
        return False
    if cleaned.lower() in _WEAK_SECRET_LITERALS:
        return False
    if len(set(cleaned)) < 8:
        return False
    return True


def resolve_app_secret_key(env=None, is_testing=None):
    """Require a strong SECRET_KEY in production; allow ephemeral key only in local dev/testing."""
    env = os.environ if env is None else env
    configured = (env.get('SECRET_KEY') or '').strip()
    if is_production_runtime(env=env, is_testing=is_testing):
        if not validate_production_secret_key(configured):
            raise RuntimeError(
                "FATAL: Production requires a strong SECRET_KEY environment variable "
                "(at least 32 characters with sufficient entropy). Refusing to start."
            )
        return configured

    if configured and configured.lower() not in _WEAK_SECRET_LITERALS:
        return configured
    app.logger.info("Generated ephemeral cryptographic SECRET_KEY for non-production environment.")
    return _secrets.token_hex(32)


app.secret_key = resolve_app_secret_key()

_is_secure_cookie_env = bool(os.environ.get('RENDER') or os.environ.get('DATABASE_URL'))
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=_is_secure_cookie_env,
    SESSION_COOKIE_SAMESITE='None' if _is_secure_cookie_env else 'Lax'
)

def get_csrf_token():
    from flask import session as _sess
    if 'csrf_token' not in _sess or not _sess['csrf_token']:
        _sess['csrf_token'] = _secrets.token_hex(32)
    return _sess['csrf_token']

app.jinja_env.globals['csrf_token'] = get_csrf_token

@app.before_request
def ensure_session_csrf_token():
    from flask import session as _sess
    if _sess.get('user_id'):
        if 'csrf_token' not in _sess or not _sess['csrf_token']:
            _sess['csrf_token'] = _secrets.token_hex(32)

@app.before_request
def csrf_protect_state_changing_requests():
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        if (app.testing or app.config.get('TESTING')) and not app.config.get('ENFORCE_CSRF_IN_TEST'):
            return None
        if request.path in ('/login', '/logout', '/api/driver_login', '/api/app_login', '/api/admin_reset_password'):
            return None
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer ') or request.headers.get('X-Admin-Token') or request.headers.get('X-Driver-Token'):
            return None
        from flask import session as _sess
        if _sess.get('user_id'):
            sent_token = (
                request.headers.get('X-CSRF-Token') or 
                request.headers.get('X-CSRFToken') or 
                request.headers.get('X-XSRF-TOKEN') or
                request.form.get('csrf_token') or 
                (request.is_json and isinstance(request.get_json(silent=True), dict) and request.get_json(silent=True).get('csrf_token'))
            )
            expected_token = _sess.get('csrf_token')
            if not expected_token or not sent_token or not _hmac.compare_digest(str(sent_token), str(expected_token)):
                app.logger.warning(f"CSRF validation failed on {request.method} {request.path}")
                if request.is_json or request.path.startswith('/api/'):
                    return jsonify({'error': 'CSRF validation failed: Missing or invalid CSRF token'}), 403
                return render_template('login.html', error='Session expired or invalid security token. Please log in again.'), 403

@app.after_request
def add_security_headers(response):
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Content-Security-Policy'] = (
        "object-src 'none'; base-uri 'self'; "
        "frame-ancestors 'self' https://localhost capacitor://localhost http://localhost https://waste-route-optimizer-190z.onrender.com;"
    )
    if request.is_secure or request.headers.get('X-Forwarded-Proto', '').lower() == 'https':
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    if request.path in ('/', '/admin', '/dashboard', '/routes', '/live', '/generate', '/driver', '/master-customers', '/saved-templates') or request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    from flask import session as _sess
    if 'csrf_token' in _sess and _sess['csrf_token']:
        response.headers['X-CSRF-Token'] = _sess['csrf_token']
        response.set_cookie(
            'XSRF-TOKEN',
            _sess['csrf_token'],
            httponly=False,
            secure=_is_secure_cookie_env,
            samesite='None' if _is_secure_cookie_env else 'Lax',
            path='/'
        )
    return response

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# Models
class User(db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(50), unique=True)
    password_hash = db.Column(db.String(255))
    role = db.Column(db.String(20))
    truck_id = db.Column(db.Integer)
    name = db.Column(db.String(100))
    assigned_template_id = db.Column(db.Integer, nullable=True)
    generation_id = db.Column(db.String(36), nullable=True, index=True)
    assignment_revision = db.Column(db.BigInteger, nullable=False, default=0)
    email = db.Column(db.String(120), unique=True, nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    is_superadmin = db.Column(db.Boolean, default=False, nullable=False)
    auth_version = db.Column(db.Integer, default=1, nullable=False)
    last_login = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    def set_password(self, password):
        from werkzeug.security import generate_password_hash
        self.password_hash = generate_password_hash(password)

class Truck(db.Model):
    __tablename__ = 'trucks'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(64), nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

class UserPermission(db.Model):
    __tablename__ = 'user_permissions'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='CASCADE'), index=True, nullable=False)
    permission = db.Column(db.String(80), nullable=False, index=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    __table_args__ = (db.UniqueConstraint('user_id', 'permission', name='uq_user_permission'),)

class AdminAuditLog(db.Model):
    __tablename__ = 'admin_audit_logs'
    id = db.Column(db.Integer, primary_key=True)
    acting_admin_id = db.Column(db.Integer, nullable=True, index=True)
    acting_username = db.Column(db.String(50), nullable=True)
    target_user_id = db.Column(db.Integer, nullable=True, index=True)
    target_username = db.Column(db.String(50), nullable=True)
    action = db.Column(db.String(80), nullable=False, index=True)
    details = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now(), index=True)

class LoginAttemptTracker(db.Model):
    __tablename__ = 'login_attempt_tracker'
    id = db.Column(db.Integer, primary_key=True)
    ip_address = db.Column(db.String(64), index=True, nullable=False)
    identity = db.Column(db.String(120), index=True, nullable=True)
    attempt_time = db.Column(db.DateTime, server_default=db.func.now(), index=True, nullable=False)
    is_failed = db.Column(db.Boolean, default=True, nullable=False)

def check_login_rate_limit(ip_address, identity=None, max_attempts=5, window_seconds=900):
    try:
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=window_seconds)
        ip_failures = LoginAttemptTracker.query.filter(
            LoginAttemptTracker.ip_address == ip_address,
            LoginAttemptTracker.is_failed == True,
            LoginAttemptTracker.attempt_time >= cutoff
        ).count()
        if ip_failures >= max_attempts:
            return False, "Too many failed login attempts from this network. Please wait 15 minutes before trying again."
        if identity:
            clean_ident = identity.lower().strip()
            ident_failures = LoginAttemptTracker.query.filter(
                db.func.lower(LoginAttemptTracker.identity) == clean_ident,
                LoginAttemptTracker.is_failed == True,
                LoginAttemptTracker.attempt_time >= cutoff
            ).count()
            if ident_failures >= max_attempts:
                return False, "Too many failed attempts for this account. Please wait 15 minutes before trying again."
    except Exception as e:
        app.logger.warning(f"Rate limit check warning: {e}")
    return True, None

def record_login_attempt(ip_address, identity, is_failed):
    try:
        rec = LoginAttemptTracker(
            ip_address=ip_address,
            identity=identity[:120] if identity else None,
            is_failed=is_failed
        )
        db.session.add(rec)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        app.logger.warning(f"Could not record login attempt: {e}")

def clear_login_attempts(ip_address, identity=None):
    try:
        LoginAttemptTracker.query.filter(LoginAttemptTracker.ip_address == ip_address).delete(synchronize_session=False)
        if identity:
            clean_ident = identity.lower().strip()
            LoginAttemptTracker.query.filter(db.func.lower(LoginAttemptTracker.identity) == clean_ident).delete(synchronize_session=False)
        db.session.commit()
    except Exception as e:
        db.session.rollback()

class UrlCoordinateCache(db.Model):
    __tablename__ = 'url_coordinate_cache'
    url = db.Column(db.String(500), primary_key=True)
    lat = db.Column(db.Float, nullable=False)
    lng = db.Column(db.Float, nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

class Customer(db.Model):
    __tablename__ = 'customers'
    id = db.Column(db.BigInteger().with_variant(db.Integer, "sqlite"), primary_key=True)
    name = db.Column(db.String(255))
    phone = db.Column(db.String(50))
    address = db.Column(db.Text)
    location_url = db.Column(db.Text)
    google_maps_url = db.Column(db.Text)
    lat = db.Column(db.Float)
    lng = db.Column(db.Float)
    status = db.Column(db.String(50), default='PENDING', index=True)
    truck_id = db.Column(db.Integer, index=True)
    stop_number = db.Column(db.Integer)
    confirmation = db.Column(db.String(20), default='NOT_CONFIRMED')
    deliver_bag = db.Column(db.Boolean, default=False)
    customer_status = db.Column(db.String(20), default='ACTIVE')
    geocode_quality = db.Column(db.String(20), default='UNKNOWN')
    coord_source = db.Column(db.String(20), default='UNKNOWN')
    is_manually_corrected = db.Column(db.Boolean, default=False)
    master_customer_id = db.Column(db.Integer, nullable=True)
    deployed_route_key = db.Column(db.String(64), nullable=True, index=True)

class Metadata(db.Model):
    __tablename__ = 'metadata_store'
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text)


class SavedTemplate(db.Model):
    __tablename__ = 'saved_templates'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    metadata_json = db.Column(db.Text)
    customers_json = db.Column(db.Text)
    is_assigned_instance = db.Column(db.Boolean, default=False, index=True)


class RouteDeployment(db.Model):
    __tablename__ = 'route_deployments'
    id = db.Column(db.Integer, primary_key=True)
    template_id = db.Column(db.Integer, nullable=False, index=True)
    template_name = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='ACTIVE', index=True)
    route_keys_json = db.Column(db.Text, nullable=True)
    deployed_at = db.Column(db.DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    deactivated_at = db.Column(db.DateTime, nullable=True)
    deployed_by = db.Column(db.String(100), nullable=True)


class DriverRouteAssignment(db.Model):
    """Independent per-driver, day-wise route assignment with its own immutable route snapshot."""
    __tablename__ = 'driver_route_assignments'
    id = db.Column(db.Integer, primary_key=True)
    driver_id = db.Column(db.Integer, nullable=False, index=True)
    truck_id = db.Column(db.Integer, nullable=True, index=True)
    day_label = db.Column(db.String(40), nullable=False, index=True)
    source_template_id = db.Column(db.Integer, nullable=True, index=True)
    snapshot_template_id = db.Column(db.Integer, nullable=True, index=True)
    route_name = db.Column(db.String(200), nullable=False)
    status = db.Column(db.String(24), nullable=False, default='ASSIGNED', index=True)  # ASSIGNED | IN_PROGRESS | COMPLETED
    route_date = db.Column(db.String(20), nullable=True, index=True)  # YYYY-MM-DD actual route date
    route_session_id = db.Column(db.String(64), nullable=True, index=True)
    is_active_session = db.Column(db.Boolean, default=False, nullable=False, index=True)
    assigned_at = db.Column(db.DateTime, default=lambda: datetime.datetime.now(datetime.timezone.utc), nullable=False)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        eff_route_dt = self.route_date or (
            self.started_at.strftime('%Y-%m-%d') if self.started_at
            else (self.assigned_at.strftime('%Y-%m-%d') if self.assigned_at else None)
        )
        comp_date = self.completed_at.strftime('%Y-%m-%d') if self.completed_at else None
        comp_time = self.completed_at.strftime('%H:%M:%S') if self.completed_at else None
        return {
            'id': self.id,
            'driver_id': self.driver_id,
            'truck_id': self.truck_id,
            'day_label': self.day_label,
            'source_template_id': self.source_template_id,
            'snapshot_template_id': self.snapshot_template_id,
            'route_name': self.route_name,
            'status': self.status,
            'route_date': eff_route_dt,
            'completion_date': comp_date,
            'completion_time': comp_time,
            'route_session_id': self.route_session_id,
            'is_active_session': bool(self.is_active_session),
            'assigned_at': self.assigned_at.isoformat() if self.assigned_at else None,
            'started_at': self.started_at.isoformat() if self.started_at else None,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None,
        }

class MasterCustomer(db.Model):
    __tablename__ = 'master_customers'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(255), nullable=False)
    phone = db.Column(db.String(50), nullable=True)
    address = db.Column(db.Text, nullable=False)
    location_url = db.Column(db.Text, nullable=True)
    google_maps_url = db.Column(db.Text, nullable=True)
    lat = db.Column(db.Float, nullable=True)
    lng = db.Column(db.Float, nullable=True)
    deliver_bag = db.Column(db.Boolean, default=False)
    customer_status = db.Column(db.String(20), default='ACTIVE', index=True)
    geocode_quality = db.Column(db.String(20), default='UNKNOWN')
    coord_source = db.Column(db.String(20), default='UNKNOWN')
    is_manually_corrected = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())

    def to_dict(self, templates=None):
        maps_url = self.google_maps_url or self.location_url or ''
        return {
            'id': self.id,
            'name': self.name,
            'phone': self.phone or '',
            'address': self.address or '',
            'location_url': maps_url,
            'google_maps_url': maps_url,
            'lat': self.lat,
            'lng': self.lng,
            'deliver_bag': bool(self.deliver_bag),
            'customer_status': self.customer_status or 'ACTIVE',
            'geocode_quality': self.geocode_quality or 'UNKNOWN',
            'coord_source': self.coord_source or 'UNKNOWN',
            'is_manually_corrected': bool(self.is_manually_corrected),
            'created_at': self.created_at.strftime('%Y-%m-%d %H:%M:%S') if self.created_at else None,
            'templates': templates or []
        }

class AssignmentGlobalSequence(db.Model):
    __tablename__ = 'assignment_global_sequence'
    id = db.Column(db.Integer, primary_key=True)
    current_revision = db.Column(db.BigInteger, nullable=False, default=1)

class DriverLifecycleLedger(db.Model):
    __tablename__ = 'driver_lifecycle_ledger'
    generation_id = db.Column(db.String(36), primary_key=True)
    driver_id = db.Column(db.Integer, nullable=False, index=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    deleted_at = db.Column(db.DateTime, nullable=True)
    last_revision = db.Column(db.BigInteger, nullable=False, default=0)

class AssignmentOutbox(db.Model):
    __tablename__ = 'assignment_outbox'
    id = db.Column(db.Integer, primary_key=True)
    op_id = db.Column(db.String(36), index=True, nullable=True)
    driver_id = db.Column(db.Integer, nullable=False, index=True)
    generation_id = db.Column(db.String(36), nullable=True, index=True)
    revision = db.Column(db.BigInteger, nullable=False, default=0, index=True)
    target_truck = db.Column(db.Integer, nullable=True)
    previous_truck = db.Column(db.Integer, nullable=True)
    mutation_type = db.Column(db.String(30), nullable=True)
    action = db.Column(db.String(20), nullable=True)
    affected_drivers_json = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(30), default='PREPARED', index=True)
    version = db.Column(db.Integer, default=1, nullable=False)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())

class TruckTelemetryHistory(db.Model):
    __tablename__ = 'truck_telemetry_history'
    event_id = db.Column(db.String(64), primary_key=True)
    driver_id = db.Column(db.Integer, nullable=True, index=True)
    truck_id = db.Column(db.Integer, nullable=False, index=True)
    assignment_id = db.Column(db.String(64), nullable=True)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    accuracy = db.Column(db.Float, nullable=True)
    speed = db.Column(db.Float, nullable=True)
    bearing = db.Column(db.Float, nullable=True)
    provider = db.Column(db.String(32), nullable=True)
    capture_time = db.Column(db.BigInteger, nullable=False, index=True) # milliseconds
    sequence_number = db.Column(db.BigInteger, nullable=True)
    synced_at = db.Column(db.DateTime, server_default=db.func.now(), index=True)

    def to_dict(self):
        return {
            'event_id': self.event_id,
            'driver_id': self.driver_id,
            'truck_id': self.truck_id,
            'assignment_id': self.assignment_id,
            'latitude': self.latitude,
            'longitude': self.longitude,
            'accuracy': self.accuracy,
            'speed': self.speed,
            'bearing': self.bearing,
            'provider': self.provider,
            'capture_time': self.capture_time,
            'sequence_number': self.sequence_number,
            'synced_at': self.synced_at.strftime('%Y-%m-%d %H:%M:%S') if self.synced_at else None
        }


GPS_FRESHNESS_THRESHOLD_MS = 120_000      # 2 minutes: consistent fresh GPS & active heartbeat window
OFFLINE_PRESENCE_CUTOFF_MS = 900_000      # 15 minutes: max stale window without presence/GPS before Offline
WEAK_GPS_ACCURACY_METERS = 30.0           # Accuracy > 30m classifies as Weak GPS
MAX_CLOCK_SKEW_MS = 60_000                # Reject future timestamps beyond 60s clock drift


def normalize_timestamp_ms(val, now_ms=None, allow_legacy_small_int=False):
    """Parse epoch (s/ms/us/ns) or ISO-8601 timestamp into epoch ms, rejecting invalid/future values."""
    import math
    from datetime import datetime, timezone

    if val is None or isinstance(val, bool):
        return None, False, 'empty'

    ref_now = int(now_ms if now_ms is not None else time.time() * 1000)
    ms_val = None

    if isinstance(val, (int, float)):
        if not math.isfinite(val) or val <= 0:
            return None, False, 'non_positive'
        num = float(val)
    elif isinstance(val, str):
        s = val.strip()
        if not s:
            return None, False, 'empty'
        try:
            num = float(s)
            if not math.isfinite(num) or num <= 0:
                return None, False, 'non_positive'
        except ValueError:
            num = None
            try:
                iso = s[:-1] + '+00:00' if s.endswith('Z') else s
                dt = datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ms_val = int(round(dt.timestamp() * 1000.0))
            except Exception:
                return None, False, 'unparseable'
    else:
        return None, False, 'unsupported_type'

    if ms_val is None:
        if 1_000_000_000 <= num < 10_000_000_000:
            # 10-digit Unix seconds -> milliseconds
            ms_val = int(round(num * 1000.0))
        elif 10_000_000_000 <= num < 100_000_000_000_000:
            # Milliseconds
            ms_val = int(round(num))
        elif 100_000_000_000_000 <= num < 100_000_000_000_000_000:
            # Microseconds -> milliseconds
            ms_val = int(round(num / 1000.0))
        elif num >= 100_000_000_000_000_000:
            # Nanoseconds -> milliseconds
            ms_val = int(round(num / 1_000_000.0))
        elif allow_legacy_small_int and num > 0:
            ms_val = int(round(num))
        else:
            return None, False, 'invalid_unit_or_epoch'

    if ms_val <= 0:
        return None, False, 'non_positive'
    if ms_val > ref_now + MAX_CLOCK_SKEW_MS:
        return None, False, 'future_timestamp'
    return ms_val, True, 'ok'


class RevokedToken(db.Model):
    """Persists explicitly logged-out token JTIs so stale background requests cannot re-authenticate."""
    __tablename__ = 'revoked_tokens'
    jti = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    revoked_at = db.Column(db.BigInteger, nullable=False, default=lambda: int(time.time() * 1000))


class DriverLiveState(db.Model):
    """Latest authoritative driver presence, GPS availability, and validated coordinates."""
    __tablename__ = 'driver_live_states'
    driver_id = db.Column(db.Integer, primary_key=True)
    truck_id = db.Column(db.Integer, nullable=True, index=True)
    status = db.Column(db.String(32), default='offline', nullable=False)
    location_available = db.Column(db.Boolean, default=False, nullable=False)
    gps_permission = db.Column(db.String(24), nullable=True)
    location_provider = db.Column(db.String(32), nullable=True)
    last_error = db.Column(db.String(160), nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    accuracy = db.Column(db.Float, nullable=True)
    speed = db.Column(db.Float, nullable=True)
    heading = db.Column(db.Float, nullable=True)
    heartbeat_at = db.Column(db.BigInteger, default=0, nullable=False)
    location_at = db.Column(db.BigInteger, default=0, nullable=False)
    updated_at = db.Column(db.BigInteger, default=0, nullable=False)
    active_session_id = db.Column(db.String(64), nullable=True)
    logged_out_at = db.Column(db.BigInteger, default=0, nullable=False)
    active_route_session_id = db.Column(db.String(64), nullable=True)
    completed_route_session_id = db.Column(db.String(64), nullable=True)
    completed_token_jti = db.Column(db.String(64), nullable=True)
    route_completed_at = db.Column(db.BigInteger, default=0, nullable=False)

    def to_dict(self, now_ms=None):
        ref_now = int(now_ms if now_ms is not None else time.time() * 1000)
        hb_norm, hb_ok, _ = normalize_timestamp_ms(self.heartbeat_at, now_ms=ref_now)
        loc_norm, loc_ok, _ = normalize_timestamp_ms(self.location_at, now_ms=ref_now)
        hb_ts = hb_norm if hb_ok else 0
        loc_ts = loc_norm if loc_ok else 0

        coords_ok, valid_lat, valid_lng = is_valid_gps_coord(self.latitude, self.longitude)
        raw_status = (self.status or 'offline').strip().lower()
        perm_denied = (self.gps_permission or '').strip().lower() == 'denied'

        hb_age = max(0, ref_now - hb_ts) if hb_ts > 0 else None
        loc_age = max(0, ref_now - loc_ts) if loc_ts > 0 else None

        has_fresh_hb = (raw_status != 'offline') and (hb_age is not None and hb_age <= GPS_FRESHNESS_THRESHOLD_MS)
        has_fresh_loc = (
            raw_status != 'offline'
            and not perm_denied
            and coords_ok
            and bool(self.location_available)
            and loc_age is not None
            and loc_age <= GPS_FRESHNESS_THRESHOLD_MS
        )
        is_stale_loc = (
            raw_status != 'offline'
            and not has_fresh_hb
            and coords_ok
            and loc_age is not None
            and GPS_FRESHNESS_THRESHOLD_MS < loc_age <= OFFLINE_PRESENCE_CUTOFF_MS
        )

        last_known_lat = valid_lat if (coords_ok and loc_ts > 0) else None
        last_known_lng = valid_lng if (coords_ok and loc_ts > 0) else None

        if has_fresh_loc:
            acc_val = self.accuracy
            is_weak = (acc_val is not None and acc_val > WEAK_GPS_ACCURACY_METERS)
            eff_status = 'syncing' if raw_status == 'syncing' else 'online'
            tracking_state = 'weak' if is_weak else ('syncing' if raw_status == 'syncing' else 'online')
            gps_status = 'weak' if is_weak else 'live'
            is_online = True
            has_fresh_gps = True
            eff_loc_available = True
            curr_lat, curr_lng = valid_lat, valid_lng
            curr_speed = self.speed
            curr_acc = self.accuracy
        elif has_fresh_hb:
            eff_status = 'online'
            tracking_state = 'location_unavailable'
            gps_status = 'gps_denied' if perm_denied else 'unavailable'
            is_online = True
            has_fresh_gps = False
            eff_loc_available = False
            curr_lat, curr_lng = None, None
            curr_speed = None
            curr_acc = self.accuracy if last_known_lat is not None else None
        elif is_stale_loc:
            eff_status = 'stale'
            tracking_state = 'stale'
            gps_status = 'stale'
            is_online = False
            has_fresh_gps = False
            eff_loc_available = False
            curr_lat, curr_lng = None, None
            curr_speed = None
            curr_acc = self.accuracy
        else:
            eff_status = 'offline'
            tracking_state = 'offline'
            gps_status = 'offline'
            is_online = False
            has_fresh_gps = False
            eff_loc_available = False
            curr_lat, curr_lng = None, None
            curr_speed = None
            curr_acc = self.accuracy if last_known_lat is not None else None

        return {
            'driver_id': self.driver_id,
            'truck_id': self.truck_id,
            'status': eff_status,
            'trackingState': tracking_state,
            'gpsStatus': gps_status,
            'isOnline': is_online,
            'hasFreshGps': has_fresh_gps,
            'location_available': eff_loc_available,
            'gps_permission': self.gps_permission,
            'location_provider': self.location_provider,
            'last_error': self.last_error,
            'currentLat': curr_lat,
            'currentLng': curr_lng,
            'lastKnownLat': last_known_lat,
            'lastKnownLng': last_known_lng,
            'accuracy': curr_acc,
            'speed': curr_speed,
            'heading': self.heading if has_fresh_gps else None,
            'heartbeatAt': hb_ts,
            'gpsTimestamp': loc_ts,
            'timestamp': loc_ts,
            'lastUpdated': max(hb_ts, loc_ts),
            'freshnessThresholdMs': GPS_FRESHNESS_THRESHOLD_MS,
            'offlineCutoffMs': OFFLINE_PRESENCE_CUTOFF_MS,
            'serverTime': ref_now
        }


def is_valid_gps_coord(lat_val, lng_val):
    """Validate finite geographic coordinates while rejecting Null Island (0, 0)."""
    import math
    try:
        if lat_val is None or lng_val is None:
            return False, None, None
        lat = float(lat_val)
        lng = float(lng_val)
    except (ValueError, TypeError):
        return False, None, None
    if not (math.isfinite(lat) and math.isfinite(lng)):
        return False, None, None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return False, None, None
    if abs(lat) < 0.0001 and abs(lng) < 0.0001:
        return False, None, None
    return True, lat, lng


def _clamp_firebase_telemetry_values(speed_val=None, heading_val=None, accuracy_val=None):
    """Normalize speed [0..300], heading [0..360), accuracy >= 0 for Firebase RTDB rules."""
    import math
    safe_speed = 0.0
    if speed_val is not None:
        try:
            sp = float(speed_val)
            if math.isfinite(sp) and sp >= 0:
                safe_speed = min(sp, 300.0)
        except (ValueError, TypeError):
            pass

    safe_heading = 0.0
    if heading_val is not None:
        try:
            hd = float(heading_val)
            if math.isfinite(hd):
                safe_heading = hd % 360.0
        except (ValueError, TypeError):
            pass

    safe_acc = 0.0
    if accuracy_val is not None:
        try:
            ac = float(accuracy_val)
            if math.isfinite(ac) and ac >= 0:
                safe_acc = ac
        except (ValueError, TypeError):
            pass
    return safe_speed, safe_heading, safe_acc


def _sync_driver_assignment_best_effort(driver):
    """Ensure /driver_assignments/{driver.id} in Firebase RTDB matches SQLite on login/session restore."""
    if not driver or getattr(driver, 'role', None) != 'DRIVER':
        return
    if app.config.get('TESTING'):
        if app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False):
            try:
                set_driver_rtdb_assignment(driver.id, driver.truck_id, retries=1, timeout=3)
            except Exception as sync_err:
                app.logger.warning(f"Best-effort driver assignment RTDB sync skipped for driver {driver.id}: {sync_err}")
        return
    did = int(driver.id)
    tid = driver.truck_id
    def _bg_sync():
        try:
            with app.app_context():
                set_driver_rtdb_assignment(did, tid, retries=1, timeout=3)
        except Exception as sync_err:
            app.logger.warning(f"Best-effort driver assignment RTDB sync skipped for driver {did}: {sync_err}")
    threading.Thread(target=_bg_sync, daemon=True).start()


def upsert_driver_live_state(
    driver_id,
    truck_id=None,
    status='online',
    location_available=None,
    gps_permission=None,
    location_provider=None,
    last_error=None,
    latitude=None,
    longitude=None,
    accuracy=None,
    speed=None,
    heading=None,
    heartbeat_at=None,
    location_at=None,
    clear_coords=False,
    commit=True
):
    """Upsert durable live driver presence and latest validated coordinates without fabricating positions."""
    now_ms = int(time.time() * 1000)
    state = db.session.get(DriverLiveState, int(driver_id))
    if not state:
        state = DriverLiveState(driver_id=int(driver_id))
        db.session.add(state)

    if truck_id is not None:
        try:
            new_tid = int(truck_id)
        except (ValueError, TypeError):
            new_tid = None
        if state.truck_id is not None and new_tid != state.truck_id:
            # Driver switched trucks: clear old coordinates tied to previous truck
            state.latitude = None
            state.longitude = None
            state.accuracy = None
            state.speed = 0.0
            state.heading = 0.0
            state.location_at = 0
            state.location_available = False
        state.truck_id = new_tid
    elif clear_coords:
        state.truck_id = None

    clean_status = (status or 'offline').strip().lower()
    if clean_status not in ('online', 'offline', 'syncing', 'active', 'stale'):
        clean_status = 'online'
    state.status = 'online' if clean_status == 'active' else clean_status

    if gps_permission is not None:
        state.gps_permission = str(gps_permission)[:24]
    if location_provider is not None:
        state.location_provider = str(location_provider)[:32]
    if last_error is not None:
        state.last_error = str(last_error)[:160]

    hb_norm, hb_ok, _ = normalize_timestamp_ms(heartbeat_at, now_ms=now_ms, allow_legacy_small_int=True)
    eff_hb = hb_norm if hb_ok else now_ms
    if eff_hb >= (state.heartbeat_at or 0):
        state.heartbeat_at = eff_hb

    coords_ok, valid_lat, valid_lng = is_valid_gps_coord(latitude, longitude)
    if clear_coords or state.status == 'offline':
        state.latitude = None
        state.longitude = None
        state.accuracy = None
        state.speed = None
        state.heading = None
        state.location_available = False
        if clear_coords:
            state.location_at = 0
    elif coords_ok:
        loc_norm, loc_ok, _ = normalize_timestamp_ms(location_at, now_ms=now_ms, allow_legacy_small_int=True)
        if location_at is not None and not loc_ok:
            # Explicit location timestamp was invalid or in the future -> do not store as valid GPS fix
            coords_ok = False
        else:
            eff_loc_ts = loc_norm if loc_ok else eff_hb
            if eff_loc_ts >= (state.location_at or 0):
                s_spd, s_hdg, s_acc = _clamp_firebase_telemetry_values(speed, heading, accuracy)
                state.latitude = valid_lat
                state.longitude = valid_lng
                state.accuracy = s_acc if accuracy is not None else state.accuracy
                state.speed = s_spd if speed is not None else state.speed
                state.heading = s_hdg if heading is not None else state.heading
                state.location_at = eff_loc_ts
                state.location_available = True if location_available is None else bool(location_available)
                state.last_error = None
    if not (clear_coords or state.status == 'offline') and not coords_ok and location_available is not None:
        existing_loc_at = int(state.location_at or 0)
        has_stored_coords = is_valid_gps_coord(state.latitude, state.longitude)[0]
        if not bool(location_available):
            err_l = (str(last_error or state.last_error or '')).lower()
            perm_denied = (str(gps_permission or state.gps_permission or '').strip().lower() == 'denied')
            fix_still_fresh = (
                has_stored_coords
                and existing_loc_at > 0
                and (existing_loc_at >= eff_hb or (eff_hb - existing_loc_at) <= GPS_FRESHNESS_THRESHOLD_MS)
            )
            explicit_hardware_off = perm_denied or ('disabled' in err_l) or ('denied' in err_l)
            if fix_still_fresh and not explicit_hardware_off:
                # Never allow a non-coordinate keepalive heartbeat to erase a fresher/active live GPS fix
                state.location_available = True
            else:
                state.location_available = False
                if existing_loc_at == 0:
                    state.latitude = None
                    state.longitude = None
                    state.speed = None
        else:
            if has_stored_coords and existing_loc_at > 0:
                state.location_available = True

    state.updated_at = max(state.updated_at or 0, now_ms)
    if commit:
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.warning(f"Error committing DriverLiveState for driver {driver_id}: {e}")
    return state


def build_fleet_telemetry_snapshot(now_ms=None):
    """Return latest verified telemetry & presence per active assigned truck from SQL."""
    ref_now = int(now_ms if now_ms is not None else time.time() * 1000)
    snapshot = {}
    drivers = User.query.filter(
        User.role == 'DRIVER',
        User.is_active == True,
        User.truck_id != None
    ).all()
    driver_by_id = {d.id: d for d in drivers}

    try:
        states = DriverLiveState.query.all()
    except Exception:
        states = []

    for st in states:
        drv = driver_by_id.get(st.driver_id)
        if not drv or drv.truck_id is None or st.truck_id != drv.truck_id:
            continue
        tid_str = str(drv.truck_id)
        row = st.to_dict(now_ms=ref_now)
        row['driverName'] = drv.name or drv.username
        row['truckId'] = drv.truck_id
        existing = snapshot.get(tid_str)
        if not existing or (row.get('lastUpdated', 0) >= existing.get('lastUpdated', 0)):
            snapshot[tid_str] = row

    return snapshot


def _parse_optional_truck_id(raw_val):
    """Parse optional truck_id into None (unassigned) or a positive integer ID."""
    if raw_val is None or isinstance(raw_val, bool):
        if isinstance(raw_val, bool):
            raise ValueError('Truck ID must be a positive integer')
        return None, False
    s = str(raw_val).strip()
    if s == '' or s.lower() in ('none', 'null', 'unassigned'):
        return None, False
    tid = int(s)
    if tid <= 0:
        raise ValueError('Truck ID must be a positive integer')
    return tid, True


def _find_conflicting_active_drivers(truck_id, exclude_driver_id=None):
    """Return active DRIVER accounts currently holding truck_id (excluding exclude_driver_id)."""
    q = User.query.filter(
        User.role == 'DRIVER',
        User.is_active == True,
        User.truck_id == int(truck_id)
    )
    if exclude_driver_id is not None:
        q = q.filter(User.id != int(exclude_driver_id))
    return q.order_by(User.id.asc()).all()


def detect_truck_assignment_conflicts():
    """Inspect active driver-to-truck assignments and report duplicate truck_id holders without altering rows."""
    drivers = User.query.filter(
        User.role == 'DRIVER',
        User.is_active == True,
        User.truck_id.isnot(None)
    ).order_by(User.truck_id.asc(), User.id.asc()).all()
    grouped = {}
    for d in drivers:
        grouped.setdefault(int(d.truck_id), []).append(d)

    conflicts = []
    for tid, holders in sorted(grouped.items()):
        if len(holders) > 1:
            conflicts.append({
                'truck_id': tid,
                'drivers': [
                    {
                        'id': h.id,
                        'name': h.name or h.username,
                        'username': h.username,
                        'assigned_template_id': getattr(h, 'assigned_template_id', None)
                    }
                    for h in holders
                ]
            })
    return conflicts


def _truck_conflict_error_response(truck_id, conflicts, prefix=None):
    holder_names = ', '.join(f"{c.name or c.username} (#{c.id})" for c in conflicts)
    msg = prefix or f"Truck {truck_id} is already assigned to {holder_names}. Release the existing assignment first."
    return jsonify({
        'success': False,
        'error': msg,
        'conflict': True,
        'truck_id': int(truck_id),
        'conflicting_drivers': [
            {'id': c.id, 'name': c.name or c.username, 'username': c.username}
            for c in conflicts
        ]
    }), 409


def _ensure_driver_truck_unique_index():
    """Install DB partial unique index for active driver truck assignments when no duplicates exist."""
    from sqlalchemy import text
    conflicts = detect_truck_assignment_conflicts()
    if conflicts:
        app.logger.warning(
            "Duplicate active driver-to-truck assignments detected (%s); unique index deferred until Admin resolves conflicts.",
            conflicts
        )
        return False, conflicts
    try:
        db.session.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_active_driver_truck "
            "ON users (truck_id) WHERE role = 'DRIVER' AND is_active = 1 AND truck_id IS NOT NULL;"
        ))
        db.session.commit()
        return True, []
    except Exception as idx_err:
        db.session.rollback()
        app.logger.warning(f"Could not create uq_users_active_driver_truck index: {idx_err}")
        return False, conflicts


def _ensure_truck_record(truck_id, name=None, commit=False):
    """Ensure an active Truck record exists for truck_id without inventing unused trucks."""
    tid = int(truck_id)
    if tid <= 0:
        return None
    trk = db.session.get(Truck, tid)
    if not trk:
        trk = Truck(id=tid, name=(name or f"Truck {tid}"), is_active=True)
        db.session.add(trk)
    elif not trk.is_active:
        trk.is_active = True
        if name:
            trk.name = name
    if commit:
        db.session.commit()
    return trk


def _get_fleet_trucks_payload():
    """Return structured fleet trucks list, currently available trucks, and unresolved conflicts."""
    active_drivers = User.query.filter(
        User.role == 'DRIVER',
        User.is_active == True,
        User.truck_id.isnot(None)
    ).order_by(User.truck_id.asc(), User.id.asc()).all()

    holders_by_tid = {}
    for d in active_drivers:
        holders_by_tid.setdefault(int(d.truck_id), []).append(d)

    truck_rows = Truck.query.filter_by(is_active=True).order_by(Truck.id.asc()).all()
    truck_by_id = {int(t.id): t for t in truck_rows}
    all_tids = sorted(set(truck_by_id.keys()) | set(holders_by_tid.keys()))

    trucks_list = []
    available_trucks = []
    conflicts = []

    for tid in all_tids:
        t_row = truck_by_id.get(tid)
        t_name = t_row.name if t_row else f"Truck {tid}"
        holders = holders_by_tid.get(tid, [])
        is_available = (len(holders) == 0)
        has_conflict = (len(holders) > 1)
        item = {
            'id': tid,
            'name': t_name,
            'is_available': is_available,
            'has_conflict': has_conflict,
            'assigned_driver_id': holders[0].id if len(holders) == 1 else None,
            'assigned_driver_name': (holders[0].name or holders[0].username) if len(holders) == 1 else None,
            'assigned_drivers': [
                {
                    'id': h.id,
                    'name': h.name or h.username,
                    'username': h.username,
                    'assigned_template_id': getattr(h, 'assigned_template_id', None)
                }
                for h in holders
            ]
        }
        trucks_list.append(item)
        if is_available:
            available_trucks.append({'id': tid, 'name': t_name})
        if has_conflict:
            conflicts.append({'truck_id': tid, 'drivers': item['assigned_drivers']})

    return trucks_list, available_trucks, conflicts


def _clear_firebase_truck_stale_gps(truck_id, id_token=None, clear_driver_meta=False):
    """Clear stale live GPS fields on Firebase /trucks/{truck_id} upon driver release or reassignment."""
    if truck_id is None:
        return
    if app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False):
        return
    try:
        tok = id_token or get_firebase_token()
        if not tok:
            return
        firebase_url = get_firebase_rtdb_url()
        patch = {
            "currentLat": None,
            "currentLng": None,
            "speed": 0,
            "heading": 0,
            "accuracy": None,
            "gpsTimestamp": None,
            "timestamp": None,
            "locationUpdatedAt": None,
            "lastUpdated": None,
            "locationAvailable": False,
            "status": "offline"
        }
        if clear_driver_meta:
            patch["driverName"] = None
            patch["driverId"] = None
        requests.patch(f"{firebase_url}/trucks/{int(truck_id)}.json?{get_firebase_auth_param(tok)}", json=patch, timeout=4)
    except Exception as fb_err:
        app.logger.warning(f"Failed clearing stale GPS for truck {truck_id}: {fb_err}")


def _clear_firebase_driver_stale_gps(driver_id, id_token=None):
    """Clear stale live GPS coordinates on Firebase /driver_locations/{driver_id} upon reassignment or logout."""
    if driver_id is None:
        return
    if app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False):
        return
    try:
        tok = id_token or get_firebase_token()
        if not tok:
            return
        firebase_url = get_firebase_rtdb_url()
        patch = {
            "currentLat": None,
            "currentLng": None,
            "speed": 0,
            "heading": 0,
            "accuracy": None,
            "gpsTimestamp": None,
            "timestamp": None,
            "lastUpdated": None,
            "locationAvailable": False,
            "status": "offline"
        }
        _fb_http_patch(f"{firebase_url}/driver_locations/{int(driver_id)}.json?{get_firebase_auth_param(tok)}", json=patch, timeout=4)
    except Exception as fb_err:
        app.logger.warning(f"Failed clearing stale GPS for driver {driver_id}: {fb_err}")


def ensure_sqlite_customers_integer_pk():
    """
    Safely migrate SQLite `customers` table if `id` is not an exact `INTEGER` primary key
    (e.g., legacy `BIGINT` schema where omitting `id` raises NOT NULL constraint failed).
    Preserves all existing rows, IDs, foreign references, and indexes.
    """
    try:
        if db.engine.dialect.name != 'sqlite':
            return False
        from sqlalchemy import text
        info = db.session.execute(text("PRAGMA table_info(customers)")).fetchall()
        if not info:
            return False
        id_col = next((row for row in info if str(row[1]).lower() == 'id'), None)
        if id_col and str(id_col[2] or '').strip().upper() == 'INTEGER' and int(id_col[5] or 0) == 1:
            return False

        col_defs = []
        col_names = []
        for row in info:
            c_name = str(row[1])
            c_type = str(row[2] or 'TEXT').strip() or 'TEXT'
            c_notnull = bool(row[3])
            c_dflt = row[4]
            col_names.append(f'"{c_name}"')
            if c_name.lower() == 'id':
                col_defs.append('"id" INTEGER NOT NULL')
            else:
                parts = [f'"{c_name}"', c_type]
                if c_notnull:
                    parts.append('NOT NULL')
                if c_dflt is not None:
                    parts.append(f'DEFAULT {c_dflt}')
                col_defs.append(' '.join(parts))

        col_defs.append('PRIMARY KEY ("id")')
        cols_csv = ', '.join(col_names)
        schema_sql = f'CREATE TABLE customers_pk_migrated ({", ".join(col_defs)})'

        db.session.execute(text("DROP TABLE IF EXISTS customers_pk_migrated"))
        db.session.execute(text(schema_sql))
        db.session.execute(text(f'INSERT INTO customers_pk_migrated ({cols_csv}) SELECT {cols_csv} FROM customers'))
        db.session.execute(text("DROP TABLE customers"))
        db.session.execute(text("ALTER TABLE customers_pk_migrated RENAME TO customers"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_status ON customers (status)"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_truck_id ON customers (truck_id)"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_deployed_route_key ON customers (deployed_route_key)"))
        db.session.commit()
        return True
    except Exception as e:
        db.session.rollback()
        app.logger.warning(f"SQLite customers INTEGER PK migration skipped/failed: {e}")
        return False


with app.app_context():
    db.create_all()
    
    from sqlalchemy import text
    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN deployed_route_key VARCHAR(64);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    for _dls_col_sql in (
        "ALTER TABLE driver_live_states ADD COLUMN active_session_id VARCHAR(64);",
        "ALTER TABLE driver_live_states ADD COLUMN logged_out_at BIGINT DEFAULT 0 NOT NULL;",
        "ALTER TABLE driver_live_states ADD COLUMN active_route_session_id VARCHAR(64);",
        "ALTER TABLE driver_live_states ADD COLUMN completed_route_session_id VARCHAR(64);",
        "ALTER TABLE driver_live_states ADD COLUMN completed_token_jti VARCHAR(64);",
        "ALTER TABLE driver_live_states ADD COLUMN route_completed_at BIGINT DEFAULT 0 NOT NULL;",
        "ALTER TABLE driver_route_assignments ADD COLUMN route_date VARCHAR(20);",
    ):
        try:
            db.session.execute(text(_dls_col_sql))
            db.session.commit()
        except Exception:
            db.session.rollback()

    try:
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_truck_id ON customers (truck_id);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_deployed_route_key ON customers (deployed_route_key);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_customers_status ON customers (status);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_saved_templates_assigned ON saved_templates (is_assigned_instance);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_route_deployments_status ON route_deployments (status);"))
        db.session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_route_deployments_single_active ON route_deployments (status) WHERE status = 'ACTIVE';"))
        db.session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_driver_active_route_session ON driver_route_assignments (driver_id) WHERE status = 'IN_PROGRESS' AND is_active_session = 1;"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_assignment_outbox_driver_id ON assignment_outbox (driver_id);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_assignment_outbox_status ON assignment_outbox (status);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_truck_telemetry_truck_capture ON truck_telemetry_history (truck_id, capture_time);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_driver_live_states_truck_id ON driver_live_states (truck_id);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("CREATE TABLE IF NOT EXISTS assignment_global_sequence (id INTEGER PRIMARY KEY, current_revision BIGINT NOT NULL DEFAULT 1);"))
        db.session.execute(text("INSERT OR IGNORE INTO assignment_global_sequence (id, current_revision) VALUES (1, 1);"))
        # Align sequence current_revision to be strictly >= maximum of all existing table revisions
        try:
            db.session.execute(text("""
                UPDATE assignment_global_sequence 
                SET current_revision = MAX(
                    current_revision,
                    COALESCE((SELECT MAX(assignment_revision) FROM users), 1),
                    COALESCE((SELECT MAX(revision) FROM assignment_outbox), 1),
                    COALESCE((SELECT MAX(last_revision) FROM driver_lifecycle_ledger), 1)
                )
                WHERE id = 1;
            """))
        except Exception:
            pass
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("CREATE TABLE IF NOT EXISTS driver_lifecycle_ledger (generation_id VARCHAR(36) PRIMARY KEY, driver_id INTEGER NOT NULL, is_active BOOLEAN NOT NULL DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, deleted_at TIMESTAMP NULL, last_revision BIGINT NOT NULL DEFAULT 0);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_lifecycle_driver_id ON driver_lifecycle_ledger (driver_id);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN generation_id VARCHAR(36);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN assignment_revision BIGINT DEFAULT 0;"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN generation_id VARCHAR(36);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN revision BIGINT DEFAULT 0;"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN action VARCHAR(20);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_assignment_outbox_driver_rev ON assignment_outbox (driver_id, revision);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_assignment_outbox_generation ON assignment_outbox (generation_id);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        # Backfill any existing driver without generation_id
        import uuid as _uuid
        drivers_to_init = User.query.filter_by(role='DRIVER').filter((User.generation_id == None) | (User.generation_id == '')).all()
        for _d in drivers_to_init:
            _gid = _uuid.uuid4().hex
            _d.generation_id = _gid
            _d.assignment_revision = max(_d.assignment_revision or 0, 1)
            _led = DriverLifecycleLedger.query.filter_by(generation_id=_gid).first()
            if not _led:
                db.session.add(DriverLifecycleLedger(
                    generation_id=_gid,
                    driver_id=_d.id,
                    is_active=True,
                    last_revision=_d.assignment_revision
                ))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN op_id VARCHAR(36);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN previous_truck INTEGER;"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN mutation_type VARCHAR(30);"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN affected_drivers_json TEXT;"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE assignment_outbox ADD COLUMN version INTEGER DEFAULT 1;"))
        db.session.commit()
    except Exception:
        db.session.rollback()

    try:
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_assignment_outbox_op_id ON assignment_outbox (op_id);"))
        db.session.commit()
    except Exception:
        db.session.rollback()
    try:
        db.session.execute(text('ALTER TABLE users ADD COLUMN truck_id INTEGER;'))
        db.session.commit()
    except:
        db.session.rollback()
        
    try:
        db.session.execute(text('ALTER TABLE users ADD COLUMN name VARCHAR(100);'))
        db.session.commit()
    except:
        db.session.rollback()
        
    try:
        db.session.execute(text('ALTER TABLE users ADD COLUMN assigned_template_id INTEGER;'))
        db.session.commit()
    except:
        db.session.rollback()
        
    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN confirmation VARCHAR(20) DEFAULT 'NOT_CONFIRMED';"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN deliver_bag BOOLEAN DEFAULT FALSE;"))
        db.session.commit()
    except:
        db.session.rollback()
        
    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN customer_status VARCHAR(20) DEFAULT 'ACTIVE';"))
        db.session.commit()
    except:
        db.session.rollback()
        
    try:
        db.session.execute(text("ALTER TABLE customers ALTER COLUMN id TYPE BIGINT;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN geocode_quality VARCHAR(20) DEFAULT 'UNKNOWN';"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN coord_source VARCHAR(20) DEFAULT 'UNKNOWN';"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN is_manually_corrected BOOLEAN DEFAULT FALSE;"))
        db.session.commit()
    except:
        db.session.rollback()
        try:
            db.session.execute(text("ALTER TABLE customers ADD COLUMN is_manually_corrected BOOLEAN DEFAULT 0;"))
            db.session.commit()
        except:
            db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN master_customer_id INTEGER;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("""
            CREATE TABLE IF NOT EXISTS master_customers (
                id INTEGER PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                phone VARCHAR(50),
                address TEXT NOT NULL,
                location_url TEXT,
                google_maps_url TEXT,
                lat FLOAT,
                lng FLOAT,
                deliver_bag BOOLEAN DEFAULT 0,
                customer_status VARCHAR(20) DEFAULT 'ACTIVE',
                geocode_quality VARCHAR(20) DEFAULT 'UNKNOWN',
                coord_source VARCHAR(20) DEFAULT 'UNKNOWN',
                is_manually_corrected BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_master_customers_status ON master_customers (customer_status);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_master_customers_name ON master_customers (name);"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE master_customers ADD COLUMN google_maps_url TEXT;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("UPDATE master_customers SET google_maps_url = location_url WHERE google_maps_url IS NULL AND location_url IS NOT NULL;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE customers ADD COLUMN google_maps_url TEXT;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("UPDATE customers SET google_maps_url = location_url WHERE google_maps_url IS NULL AND location_url IS NOT NULL;"))
        db.session.commit()
    except:
        db.session.rollback()

    ensure_sqlite_customers_integer_pk()

    # User management & granular permissions migrations
    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN email VARCHAR(120);"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN is_active BOOLEAN DEFAULT 1;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN is_superadmin BOOLEAN DEFAULT 0;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN auth_version INTEGER DEFAULT 1;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN last_login TIMESTAMP;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("ALTER TABLE users ADD COLUMN created_at TIMESTAMP;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email ON users (email) WHERE email IS NOT NULL AND email != '';"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("""
            CREATE TABLE IF NOT EXISTS user_permissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                permission VARCHAR(80) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE (user_id, permission)
            );
        """))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_user_permissions_user_id ON user_permissions (user_id);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_user_permissions_perm ON user_permissions (permission);"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        db.session.execute(text("""
            CREATE TABLE IF NOT EXISTS admin_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                acting_admin_id INTEGER,
                acting_username VARCHAR(50),
                target_user_id INTEGER,
                target_username VARCHAR(50),
                action VARCHAR(80) NOT NULL,
                details TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_acting_admin ON admin_audit_logs (acting_admin_id);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_target_user ON admin_audit_logs (target_user_id);"))
        db.session.execute(text("CREATE INDEX IF NOT EXISTS ix_audit_action ON admin_audit_logs (action);"))
        db.session.commit()
    except:
        db.session.rollback()

    # Re-evaluate existing centroid and default rows to FAILED (clearing lat/lng so they are not plotted as real coordinates)
    try:
        db.session.execute(text("""
            UPDATE customers
            SET geocode_quality = 'FAILED', lat = NULL, lng = NULL, coord_source = 'FAILED'
            WHERE (
                (abs(lat - 23.0145) < 0.003 AND abs(lng - 72.5918) < 0.003)
                OR (abs(lat - 23.0225) < 0.001 AND abs(lng - 72.5714) < 0.001)
            ) AND (is_manually_corrected IS NULL OR is_manually_corrected = FALSE);
        """))
        db.session.commit()
    except Exception as mig_e:
        db.session.rollback()

    # Specifically correct Prajapati Kirankumar / Kumud Nagar Society in customers table if present
    try:
        for c in Customer.query.filter(
            (Customer.address.like('%KUMUD NAGAR%')) | (Customer.phone.like('%9687430655%'))
        ).all():
            c.lat = 23.0744137
            c.lng = 72.5280572
            c.coord_source = 'FILE'
            c.geocode_quality = 'EXACT'
            c.is_manually_corrected = True
        db.session.commit()
    except Exception as cust_e:
        db.session.rollback()

    # Sanitize saved_templates customers_json: fix Kumud Nagar coords and clear uncorrected centroids
    try:
        for tmpl in SavedTemplate.query.all():
            if not tmpl.customers_json:
                continue
            c_list = json.loads(tmpl.customers_json or '[]')
            modified = False
            for c_item in c_list:
                c_addr = str(c_item.get('address') or '')
                c_phone = str(c_item.get('phone') or '')
                clat = c_item.get('lat')
                clng = c_item.get('lng')

                if 'KUMUD NAGAR' in c_addr.upper() or '9687430655' in c_phone:
                    if clat != 23.0744137 or clng != 72.5280572:
                        c_item['lat'] = 23.0744137
                        c_item['lng'] = 72.5280572
                        c_item['coord_source'] = 'FILE'
                        c_item['geocode_quality'] = 'EXACT'
                        c_item['is_manually_corrected'] = True
                        modified = True
                elif clat is not None and clng is not None and not c_item.get('is_manually_corrected'):
                    if (abs(clat - 23.0145) < 0.003 and abs(clng - 72.5918) < 0.003) or                        (abs(clat - 23.0225) < 0.001 and abs(clng - 72.5714) < 0.001):
                        c_item['lat'] = None
                        c_item['lng'] = None
                        c_item['geocode_quality'] = 'FAILED'
                        c_item['coord_source'] = 'FAILED'
                        modified = True
            if modified:
                tmpl.customers_json = json.dumps(c_list)
        db.session.commit()
    except Exception as tmpl_e:
        db.session.rollback()
        
    try:
        db.session.execute(text("ALTER TABLE saved_templates ADD COLUMN is_assigned_instance BOOLEAN DEFAULT FALSE;"))
        db.session.commit()
    except:
        db.session.rollback()
        try:
            db.session.execute(text("ALTER TABLE saved_templates ADD COLUMN is_assigned_instance BOOLEAN DEFAULT 0;"))
            db.session.commit()
        except:
            db.session.rollback()

    try:
        db.session.execute(text("UPDATE saved_templates SET is_assigned_instance = FALSE WHERE is_assigned_instance IS NULL;"))
        db.session.commit()
    except:
        db.session.rollback()

    try:
        drivers_with_tmpl = User.query.filter(User.assigned_template_id != None).all()
        for d in drivers_with_tmpl:
            orig_t = db.session.get(SavedTemplate, d.assigned_template_id)
            if orig_t and not getattr(orig_t, 'is_assigned_instance', False):
                inst = SavedTemplate(
                    name=orig_t.name,
                    metadata_json=orig_t.metadata_json,
                    customers_json=orig_t.customers_json,
                    is_assigned_instance=True
                )
                db.session.add(inst)
                db.session.flush()
                d.assigned_template_id = inst.id
        db.session.commit()
    except:
        db.session.rollback()
        
    from werkzeug.security import generate_password_hash
    admin_env_pass = os.environ.get('ADMIN_PASSWORD')
    admin_user = User.query.filter_by(username='admin').first()
    if not admin_user:
        init_pass = admin_env_pass or 'green@2026'
        db.session.add(User(username='admin', password_hash=generate_password_hash(init_pass), role='ADMIN', is_active=True, is_superadmin=True, email='admin@trashtrekyx.com', name='Primary Admin'))
        db.session.commit()
    else:
        if admin_env_pass:
            admin_user.password_hash = generate_password_hash(admin_env_pass)
        if not getattr(admin_user, 'is_superadmin', False) or not getattr(admin_user, 'is_active', True):
            admin_user.is_superadmin = True
            admin_user.is_active = True
        if not getattr(admin_user, 'email', None):
            admin_user.email = 'admin@trashtrekyx.com'
        if not getattr(admin_user, 'name', None):
            admin_user.name = 'Primary Admin'
        db.session.commit()

    # One-time seed of saved master templates from bundled instance/routes.db onto fresh persistent disk
    try:
        seeded_flag = Metadata.query.filter_by(key='initial_templates_seeded').first()
        if not seeded_flag:
            if SavedTemplate.query.count() == 0:
                seed_db_path = os.path.join(app.root_path, 'instance', 'routes.db')
                if os.path.exists(seed_db_path):
                    import sqlite3
                    sconn = sqlite3.connect(seed_db_path)
                    scur = sconn.cursor()
                    rows = scur.execute("SELECT name, metadata_json, customers_json, is_assigned_instance FROM saved_templates WHERE COALESCE(is_assigned_instance, 0) = 0").fetchall()
                    sconn.close()
                    for r_name, r_meta, r_custs, r_is_ass in rows:
                        db.session.add(SavedTemplate(
                            name=r_name,
                            metadata_json=r_meta,
                            customers_json=r_custs,
                            is_assigned_instance=False
                        ))
            db.session.add(Metadata(key='initial_templates_seeded', value='true'))
            db.session.commit()
    except Exception as seed_e:
        print("One-time template seed error:", seed_e)
        db.session.rollback()

    # Sync real existing trucks from assigned drivers/routes into Fleet registry & enforce partial unique index
    try:
        real_tids = set()
        for (tid,) in db.session.query(User.truck_id).filter(User.role == 'DRIVER', User.truck_id.isnot(None)).all():
            if tid and int(tid) > 0:
                real_tids.add(int(tid))
        for (tid,) in db.session.query(Customer.truck_id).filter(Customer.truck_id.isnot(None)).all():
            if tid and int(tid) > 0:
                real_tids.add(int(tid))
        ws_row = Metadata.query.filter_by(key='workspace_truck_ids').first()
        if ws_row and ws_row.value:
            try:
                for x in json.loads(ws_row.value):
                    if int(x) > 0:
                        real_tids.add(int(x))
            except Exception:
                pass
        for tid in sorted(real_tids):
            _ensure_truck_record(tid, commit=False)
        db.session.commit()
    except Exception as trk_e:
        db.session.rollback()
        app.logger.warning(f"Startup truck registry backfill warning: {trk_e}")

    _ensure_driver_truck_unique_index()

import urllib.parse

def validate_customer_name(name):
    """
    Mandatory. Reject empty or whitespace-only values. Trim spaces.
    """
    if name is None:
        return False, "Customer Name is required."
    clean = str(name).strip()
    if not clean:
        return False, "Customer Name cannot be empty or whitespace only."
    return True, clean

def validate_customer_address(address):
    """
    Mandatory. Reject empty or whitespace-only values. Preserve full address.
    """
    if address is None:
        return False, "Address is required."
    clean = str(address).strip()
    if not clean:
        return False, "Address cannot be empty or whitespace only."
    return True, clean

def validate_phone_number(phone):
    """
    Mandatory. Support Indian phone numbers and reasonable international formats.
    Support country codes (+91, 91, +1, etc.), spaces, dashes, parentheses.
    Reject letters, empty values, or invalid digit counts (must have 7 to 15 digits).
    """
    if phone is None:
        return False, "Phone Number is required."
    phone_str = str(phone).strip()
    if not phone_str:
        return False, "Phone Number is required."
    if phone_str.endswith('.0'):
        phone_str = phone_str[:-2].strip()
    if re.search(r'[a-zA-Z]', phone_str):
        return False, "Phone number contains invalid alphabetic characters."
    if not re.match(r'^\+?[0-9\s\-\.\(\)]{7,25}$', phone_str):
        return False, "Invalid phone number format."
    digits = re.sub(r'\D', '', phone_str)
    if len(digits) < 7:
        return False, "Phone number is too short (minimum 7 digits required)."
    if len(digits) > 15:
        return False, "Phone number is too long (maximum 15 digits allowed)."
    return True, phone_str

def validate_google_maps_url(url):
    """
    Mandatory. Validate that URL uses HTTPS and a recognized Google Maps domain
    or supported Google Maps short-link domain (maps.google.*, google.*/maps,
    maps.app.goo.gl, goo.gl/maps). Reject unrelated websites, deceptive hosts,
    whitespace/control-char injection, userinfo, non-443 ports, and malformed URLs.
    """
    if url is None:
        return False, "Google Maps Location URL is required."
    url_str = str(url).strip()
    if not url_str:
        return False, "Google Maps Location URL is required."
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url_str):
        return False, "Malformed Google Maps URL: whitespace or control characters are not allowed."
    if not url_str.lower().startswith('https://'):
        return False, "Google Maps URL must use HTTPS (e.g. https://maps.google.com/...)."
    try:
        parsed = urllib.parse.urlparse(url_str)
    except Exception:
        return False, "Malformed Google Maps URL."
    if parsed.scheme.lower() != 'https':
        return False, "Google Maps URL must use HTTPS."
    if parsed.username or parsed.password or '@' in (parsed.netloc or ''):
        return False, "Malformed Google Maps URL."
    try:
        if parsed.port not in (None, 443):
            return False, "Google Maps URL must use standard HTTPS port."
    except ValueError:
        return False, "Malformed Google Maps URL."
    netloc = (parsed.hostname or '').strip().lower().rstrip('.')
    if not netloc:
        return False, "Google Maps URL must contain a valid host domain."

    # Supported short links
    if netloc == 'maps.app.goo.gl':
        if len(parsed.path) > 1:
            return True, url_str
        return False, "Google Maps share link is missing location path."
    if netloc == 'goo.gl':
        if parsed.path.startswith('/maps') and len(parsed.path) > 5:
            return True, url_str
        return False, "Invalid goo.gl Maps link."

    # Google Maps subdomains: maps.google.* (e.g. maps.google.com, maps.google.co.in)
    is_maps_google = bool(re.match(r'^(?:[a-z0-9\-]+\.)*maps\.google\.(?:com|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2,3})$', netloc))
    # Main Google domains: (www.)google.*/maps or /search?*
    is_google_domain = bool(re.match(r'^(?:www\.)?google\.(?:com|co\.[a-z]{2}|com\.[a-z]{2}|[a-z]{2,3})$', netloc))

    if is_maps_google:
        return True, url_str
    elif is_google_domain and (parsed.path.startswith('/maps') or (parsed.path.startswith('/search') and 'q=' in parsed.query)):
        return True, url_str
    else:
        return False, "URL must be a valid Google Maps link (e.g. https://maps.google.com/... or https://maps.app.goo.gl/...)."

def validate_coordinates(lat, lng):
    """
    Optional coordinates validation.
    If provided: lat must be between -90 and 90, lng between -180 and 180.
    """
    lat_f = None
    lng_f = None
    if lat is not None and str(lat).strip() != '':
        try:
            lat_f = float(str(lat).strip())
            if not (-90.0 <= lat_f <= 90.0):
                return False, None, None, "Latitude must be a valid number between -90 and 90."
        except (ValueError, TypeError):
            return False, None, None, "Invalid numeric latitude value."

    if lng is not None and str(lng).strip() != '':
        try:
            lng_f = float(str(lng).strip())
            if not (-180.0 <= lng_f <= 180.0):
                return False, None, None, "Longitude must be a valid number between -180 and 180."
        except (ValueError, TypeError):
            return False, None, None, "Invalid numeric longitude value."

    return True, lat_f, lng_f, None

def extract_coords_from_gmaps_url_fast(url):
    """
    Fast sub-millisecond regex extraction of coordinates from Google Maps URLs.
    Prioritizes explicit place/pin coordinates (!3d/!4d, ?q=, ?query=, ?ll=, /search/, /dir/)
    over viewport/camera (@lat,lng) coordinates.
    """
    if not url or not isinstance(url, str):
        return None, None
    u = url.strip()
    patterns = (
        r'!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)',
        r'[?&](?:q|query)=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)',
        r'[?&]ll=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)',
        r'/(?:search|dir)/[^?#]*?(-?\d+\.\d+),(-?\d+\.\d+)',
        r'@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)',
    )
    for pat in patterns:
        m = re.search(pat, u)
        if m:
            try:
                clat, clng = float(m.group(1)), float(m.group(2))
                if math.isfinite(clat) and math.isfinite(clng) and (-90.0 <= clat <= 90.0) and (-180.0 <= clng <= 180.0):
                    if not (abs(clat) < 1e-6 and abs(clng) < 1e-6):
                        return clat, clng
            except (ValueError, TypeError):
                pass
    return None, None

def normalize_phone_for_dedup(phone):
    if not phone:
        return ''
    digits = re.sub(r'\D', '', str(phone).strip())
    if len(digits) == 12 and digits.startswith('91'):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]
    return digits if len(digits) >= 7 else ''

def normalize_address_for_dedup(address):
    if not address:
        return ''
    addr = str(address).strip().lower()
    addr = re.sub(r'[\,\.\-\/\#]', ' ', addr)
    addr = re.sub(r'\s+', ' ', addr).strip()
    return addr

def _save_url_coordinate_cache(url, lat, lng):
    try:
        with app.app_context():
            entry = UrlCoordinateCache(url=url, lat=lat, lng=lng)
            db.session.merge(entry)
            db.session.commit()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass

def resolve_gmaps_url(url):
    if not url or not isinstance(url, str):
        return None, None
    url = url.strip()

    # 1. Fast local coordinate extraction if URL string itself contains valid coordinates
    fast_lat, fast_lng = extract_coords_from_gmaps_url_fast(url)
    if fast_lat is not None and fast_lng is not None:
        _save_url_coordinate_cache(url, fast_lat, fast_lng)
        return fast_lat, fast_lng
    c_lat, c_lng = extract_lat_lng(url)
    if c_lat is not None and c_lng is not None and (-90.0 <= c_lat <= 90.0) and (-180.0 <= c_lng <= 180.0):
        if not (abs(c_lat) < 1e-6 and abs(c_lng) < 1e-6):
            _save_url_coordinate_cache(url, c_lat, c_lng)
            return c_lat, c_lng

    # 2. Check Database URL cache (persisted keyed by URL, resolved once)
    try:
        with app.app_context():
            cached = db.session.get(UrlCoordinateCache, url)
            if cached and cached.lat and cached.lng:
                return cached.lat, cached.lng
    except Exception:
        pass

    # 3. Network resolution with SSRF / DNS-rebinding protection & retry/backoff
    import urllib.parse as _urlparse
    import ipaddress as _ipaddress
    import socket as _socket

    _MAX_RESPONSE_BYTES = 2 * 1024 * 1024
    _REQUEST_TIMEOUT = (4.0, 6.0)

    def _is_forbidden_ip(ip_str):
        try:
            ip_obj = _ipaddress.ip_address(str(ip_str).split('%')[0])
            return (
                ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified
            )
        except ValueError:
            return True

    def _is_safe_maps_fetch_url(candidate_url):
        ok, _ = validate_google_maps_url(candidate_url)
        if not ok:
            return False
        try:
            parsed_u = _urlparse.urlparse(candidate_url)
            host = (parsed_u.hostname or '').strip().lower().rstrip('.')
            if not host or host in ('localhost', '127.0.0.1', '::1', '0.0.0.0'):
                return False
            try:
                _ipaddress.ip_address(host)
                # Direct IP hosts are never legitimate Google Maps domains
                return False
            except ValueError:
                pass
            infos = _socket.getaddrinfo(host, 443, type=_socket.SOCK_STREAM)
            if not infos:
                return False
            for info in infos:
                if _is_forbidden_ip(info[4][0]):
                    return False
            return True
        except Exception:
            return False

    def _safe_fetch_single_hop(target_fetch_url):
        if not _is_safe_maps_fetch_url(target_fetch_url):
            return None, None
        resp = requests.get(
            target_fetch_url,
            allow_redirects=False,
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
            stream=True
        )
        # Post-connect DNS rebinding check on actual socket peer when available
        try:
            sock = getattr(getattr(resp, 'raw', None), '_connection', None)
            sock_obj = getattr(sock, 'sock', None)
            if sock_obj is not None:
                peer = sock_obj.getpeername()
                if peer and _is_forbidden_ip(peer[0]):
                    resp.close()
                    return None, None
        except Exception:
            pass
        chunks = []
        total_read = 0
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total_read += len(chunk)
                if total_read > _MAX_RESPONSE_BYTES:
                    break
                chunks.append(chunk)
            body_text = b''.join(chunks).decode(resp.encoding or 'utf-8', errors='replace')
        except Exception:
            body_text = getattr(resp, 'text', '') or ''
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return resp, body_text

    if not _is_safe_maps_fetch_url(url):
        return None, None

    headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    for attempt in range(3):
        try:
            curr_url = url
            res = None
            res_text = ''
            for _hop in range(5):
                res, res_text = _safe_fetch_single_hop(curr_url)
                if res is None:
                    return None, None
                if res.status_code in (301, 302, 303, 307, 308) and res.headers.get('Location'):
                    next_url = _urlparse.urljoin(curr_url, res.headers['Location'])
                    if not _is_safe_maps_fetch_url(next_url):
                        return None, None
                    curr_url = next_url
                    continue
                break
            if res is None:
                continue
            target_url = getattr(res, 'url', None) or curr_url or ''

            lat, lng = None, None
            # Prefer high-confidence place coordinates in final URL or HTML before viewport @lat,lng
            for pat in (
                r'!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)',
                r'[?&](?:q|query)=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)',
                r'[?&]ll=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)',
                r'/(?:search|dir)/[^?#]*?(-?\d+\.\d+),(-?\d+\.\d+)',
            ):
                m_u = re.search(pat, target_url)
                if m_u:
                    la_c, ln_c = float(m_u.group(1)), float(m_u.group(2))
                    if (-90.0 <= la_c <= 90.0) and (-180.0 <= ln_c <= 180.0) and not (abs(la_c) < 1e-6 and abs(ln_c) < 1e-6):
                        lat, lng = la_c, ln_c
                        break

            # Preview link / embedded place pin coordinates in HTML before viewport @lat,lng
            if (lat is None or lng is None) and res_text:
                pin_html = re.search(r'!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)', res_text)
                if pin_html:
                    la_c, ln_c = float(pin_html.group(1)), float(pin_html.group(2))
                    if (-90.0 <= la_c <= 90.0) and (-180.0 <= ln_c <= 180.0) and not (abs(la_c) < 1e-6 and abs(ln_c) < 1e-6):
                        lat, lng = la_c, ln_c

            if (lat is None or lng is None) and res_text:
                preview_match = re.search(r'href="(/maps/preview/place[^"]+)"', res_text)
                if preview_match:
                    import html
                    preview_url = "https://www.google.com" + html.unescape(preview_match.group(1))
                    p_res, p_text = _safe_fetch_single_hop(preview_url)
                    if p_res is not None and p_text:
                        coord_match = re.search(r'\[null,\s*null,\s*(-?\d+\.\d+),\s*(-?\d+\.\d+)\]', p_text)
                        if coord_match:
                            lat, lng = float(coord_match.group(1)), float(coord_match.group(2))

            if (lat is None or lng is None) and res_text:
                meta_match = re.search(r'itemprop="image"\s+content="[^"]*\?center=(-?\d+\.\d+)%2C(-?\d+\.\d+)', res_text)
                if meta_match:
                    lat, lng = float(meta_match.group(1)), float(meta_match.group(2))

            # Viewport @lat,lng fallback only when no higher-confidence place pin was found
            if lat is None or lng is None:
                vp_match = re.search(r'@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)', target_url)
                if vp_match:
                    la_c, ln_c = float(vp_match.group(1)), float(vp_match.group(2))
                    if (-90.0 <= la_c <= 90.0) and (-180.0 <= ln_c <= 180.0) and not (abs(la_c) < 1e-6 and abs(ln_c) < 1e-6):
                        lat, lng = la_c, ln_c

            if lat is not None and lng is not None and (-90.0 <= lat <= 90.0) and (-180.0 <= lng <= 180.0) and not (abs(lat) < 1e-6 and abs(lng) < 1e-6):
                _save_url_coordinate_cache(url, lat, lng)
                return lat, lng

            # Place name fallback
            import urllib.parse
            unquoted_url = urllib.parse.unquote_plus(target_url)
            place_match = re.search(r'place/([^/]+)/', unquoted_url)
            if place_match:
                place_name = place_match.group(1).replace('+', ' ').strip()
                return None, place_name

            break # No valid coords found, no need to retry network
        except Exception as e:
            if attempt < 2:
                time.sleep(1.0 * (2 ** attempt))
            else:
                print(f"[GMAPS RESOLVE ERROR] Failed to resolve location link after 3 attempts: {url}. Error: {e}")

    # Never cache failed (None, None) so future attempts or manual corrections can succeed
    return None, None


def _extract_or_resolve_gmaps_coords(url):
    """Extract coordinates directly from a Google Maps URL or resolve short links safely."""
    if not url or not isinstance(url, str):
        return None, None
    url_clean = url.strip()
    if not url_clean:
        return None, None

    is_url_ok, url_res = validate_google_maps_url(url_clean)
    if not is_url_ok or not url_res:
        return None, None

    c_lat, c_lng = extract_coords_from_gmaps_url_fast(url_res)
    if (
        isinstance(c_lat, (int, float))
        and isinstance(c_lng, (int, float))
        and math.isfinite(c_lat)
        and math.isfinite(c_lng)
        and (-90.0 <= float(c_lat) <= 90.0)
        and (-180.0 <= float(c_lng) <= 180.0)
        and not (abs(float(c_lat)) < 1e-6 and abs(float(c_lng)) < 1e-6)
    ):
        return float(c_lat), float(c_lng)

    r_lat, r_lng = resolve_gmaps_url(url_res)
    if (
        isinstance(r_lat, (int, float))
        and isinstance(r_lng, (int, float))
        and math.isfinite(r_lat)
        and math.isfinite(r_lng)
        and (-90.0 <= float(r_lat) <= 90.0)
        and (-180.0 <= float(r_lng) <= 180.0)
        and not (abs(float(r_lat)) < 1e-6 and abs(float(r_lng)) < 1e-6)
    ):
        return float(r_lat), float(r_lng)

    return None, None

def clean_address_for_geocoding(addr):
    if not addr or not isinstance(addr, str):
        return ''
    s = re.sub(r'[\r\n\t]+', ' ', addr.strip())
    pin_match = re.search(r'\b(38\d{4})\b', s)
    pincode = pin_match.group(1) if pin_match else None
    
    # Strip leading flat/block/house/plot/shop/office numbers (e.g. '1760,', 'F /54,', 'B/303,')
    s = re.sub(r'^\s*(?:flat|block|house|plot|shop|office|room|survey)?\s*[a-z0-9/-]+\s*,\s*', '', s, flags=re.I)
    
    # Strip landmark clauses: 'b/h gota uhc', 'opp revati tower', 'nr. iscon cross road'
    s = re.sub(r'\b(?:b/h|behind|opp|opposite|nr\.?|near|next\s+to|beside)\s+[^,]+,?', '', s, flags=re.I)
    
    # Fix typo 'ARE' -> 'Area'
    s = re.sub(r'\bARE\b', 'Area', s, flags=re.I)
    
    # Clean up commas and spaces
    s = re.sub(r'\s*,\s*', ', ', s)
    s = re.sub(r',\s*,+', ', ', s)
    s = re.sub(r'\s+', ' ', s).strip(' ,')
    
    # Append city context if missing
    if 'ahmedabad' not in s.lower() and 'gujarat' not in s.lower():
        suffix = f', Ahmedabad, Gujarat {pincode}, India' if pincode else ', Ahmedabad, Gujarat, India'
        s += suffix
    elif pincode and pincode not in s:
        s += f' {pincode}'
    return s.strip()

def geocode_address_robust(addr):
    if not addr or not isinstance(addr, str) or not addr.strip():
        return None, None, 'FAILED'
        
    cleaned = clean_address_for_geocoding(addr)
    
    # 1. Optional Google Maps API (if GMAPS_API_KEY is set)
    gkey = os.environ.get('GMAPS_API_KEY')
    if gkey:
        try:
            import requests
            params = {
                'address': cleaned,
                'key': gkey,
                'components': 'country:IN',
                'bounds': '22.85,72.40|23.20,72.80'
            }
            res = requests.get('https://maps.googleapis.com/maps/api/geocode/json', params=params, timeout=5).json()
            if res.get('status') == 'OK' and res.get('results'):
                first = res['results'][0]
                loc = first['geometry']['location']
                glat, glng = loc['lat'], loc['lng']
                loc_type = first['geometry'].get('location_type', 'APPROXIMATE')
                types = first.get('types', [])
                # Reject country, state, city, and locality broad results
                if not any(t in types for t in ['country', 'administrative_area_level_1', 'administrative_area_level_2', 'locality']):
                    if 22.85 <= glat <= 23.20 and 72.40 <= glng <= 72.80:
                        qual = 'EXACT' if loc_type == 'ROOFTOP' else 'APPROXIMATE'
                        return glat, glng, qual
        except Exception as ge:
            print(f"Google Geocode error: {ge}")

    # 2. ArcGIS with strict point/street validation and centroid rejection
    try:
        from geopy.geocoders import ArcGIS
        arc = ArcGIS()
        queries = [cleaned]
        raw_ahmedabad = addr.strip() + ', Ahmedabad, Gujarat, India' if 'ahmedabad' not in addr.lower() else addr.strip()
        if raw_ahmedabad not in queries:
            queries.append(raw_ahmedabad)
            
        parts = [p.strip() for p in cleaned.split(',') if p.strip()]
        for k in [4, 3]:
            if len(parts) > k:
                sub_q = ", ".join(parts[-k:])
                if sub_q not in queries:
                    queries.append(sub_q)
                    
        for q in queries:
            try:
                loc = arc.geocode(q, timeout=5)
                if loc:
                    clat, clng = loc.latitude, loc.longitude
                    raw = loc.raw or {}
                    score = raw.get('score', 0)
                    addr_type = raw.get('attributes', {}).get('Addr_type', '')
                    matched_addr = loc.address.strip() if hasattr(loc, 'address') and loc.address else ''
                    
                    # Treat city, locality, and administrative level results as FAILED
                    if matched_addr in ['Ahmedabad, Gujarat', 'Ahmedabad', 'Ahmedabad, India'] or addr_type in ['City', 'Locality', 'Admin', 'Region', 'Country']:
                        continue
                    if abs(clat - 23.0145) < 0.003 and abs(clng - 72.5918) < 0.003:
                        continue
                    if abs(clat - 23.0225) < 0.001 and abs(clng - 72.5714) < 0.001:
                        continue
                        
                    # Validate within Ahmedabad metro bounds
                    if 22.85 <= clat <= 23.20 and 72.40 <= clng <= 72.80:
                        # Strict EXACT rule: only high-score PointAddress is EXACT
                        if score >= 90 and (addr_type == 'PointAddress' or 'point' in addr_type.lower()):
                            return clat, clng, 'EXACT'
                        elif score >= 80:
                            return clat, clng, 'APPROXIMATE'
            except Exception:
                pass
    except Exception as ae:
        print(f"ArcGIS Geocode error: {ae}")

    return None, None, 'FAILED'

def extract_lat_lng(coord_str):
    if pd.isna(coord_str): return None, None
    match = re.search(r'(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)', str(coord_str).strip())
    return (float(match.group(1)), float(match.group(2))) if match else (None, None)

def read_data_file(filepath):
    ext = os.path.splitext(filepath)[1].lower()
    df = None
    if ext == '.csv':
        df = pd.read_csv(filepath)
    elif ext == '.xlsx':
        df = pd.read_excel(filepath)
    elif ext == '.docx':
        doc = Document(filepath)
        if doc.tables:
            table = doc.tables[0]
            data = [[cell.text for cell in row.cells] for row in table.rows]
            df = pd.DataFrame(data[1:], columns=data[0])
    
    if df is None or df.empty: return []

    # Auto-detect missing headers (if a column name is a URL or a pure integer)
    has_no_header = any('http' in str(c) or 'maps.app' in str(c) for c in df.columns)
    if has_no_header:
        new_row = pd.DataFrame([df.columns], columns=df.columns)
        df = pd.concat([new_row, df], ignore_index=True)
        df.columns = [str(i) for i in range(len(df.columns))]

    cols = [str(c).lower() for c in df.columns]
    df.columns = cols
    
    coord_col = next((c for c in cols if 'coord' in c or ('lat' in c and 'lon' in c) or ('lat' in c and 'lng' in c)), None)
    lat_col = next((c for c in cols if 'lat' in c), None) if not coord_col else None
    lng_col = next((c for c in cols if 'lng' in c or 'lon' in c), None) if not coord_col else None

    # Smart detect URL
    loc_url_col = next((c for c in cols if ('location' in c or 'map' in c or 'link' in c or 'url' in c) and c != coord_col and c != lat_col and c != lng_col), None)
    if not loc_url_col:
        for c in cols:
            first_val = str(df[c].dropna().head(1).iloc[0]) if len(df[c].dropna()) else ""
            if 'http' in first_val or 'maps.app' in first_val or 'goo.gl' in first_val:
                loc_url_col = c
                break


    def is_sr_col(c):
        c_low = str(c).lower().strip()
        if any(p in c_low for p in ['phone', 'mobile', 'contact', 'tel', 'cell', 'whatsapp', 'ward', 'flat', 'house', 'plot', 'door', 'pincode', 'pin', 'zip']):
            return False
        if c_low in ['id', 'no', 'no.', '#', 's_no', 's.no', 'sr_no', 'sr.no', 'sr. no.', 'sr no', 'sr. no', 'serial']:
            return True
        if c_low.startswith('sr') or 'serial' in c_low or 's.no' in c_low or 'sr_no' in c_low:
            return True
        return False

    sr_no_col = next((c for c in cols if is_sr_col(c)), None)
    
    name_col = next((c for c in cols if 'name' in c), None)
    if not name_col:
        for c in cols:
            if c != loc_url_col and c != coord_col:
                first_val = str(df[c].dropna().head(1).iloc[0]) if len(df[c].dropna()) else ""
                if not first_val.isdigit() and len(first_val) > 2 and len(first_val) < 50:
                    name_col = c
                    break
        if not name_col: name_col = cols[0]

    address_col = next((c for c in cols if 'address' in c), None)
    if not address_col:
        max_len = 0
        for c in cols:
            if c not in [loc_url_col, name_col, coord_col]:
                avg_len = df[c].astype(str).str.len().mean()
                if avg_len > max_len:
                    max_len = avg_len
                    address_col = c

    phone_col = next((c for c in cols if any(p in c for p in ['phone', 'mobile', 'contact', 'cell', 'tel', 'whatsapp'])), None)
    if not phone_col:
        for c in cols:
            if c not in [loc_url_col, name_col, coord_col, address_col, sr_no_col]:
                first_val = str(df[c].dropna().head(1).iloc[0]) if len(df[c].dropna()) else ""
                clean_val = ''.join(filter(str.isdigit, first_val))
                if len(clean_val) >= 9 and len(clean_val) <= 15:
                    phone_col = c
                    break
                    
    urls_to_resolve = set()
    for _, row in df.iterrows():
          # Fix shifted URLs
          loc_url_raw = row.get(loc_url_col) if loc_url_col and not pd.isna(row.get(loc_url_col)) else ""
          if not loc_url_raw or 'http' not in str(loc_url_raw):
              for val in row:
                  if pd.notna(val) and isinstance(val, str) and 'http' in val:
                      loc_url_raw = val
                      break
          if loc_url_raw:
              url_match = re.search(r'(https?://[^\s]+)', str(loc_url_raw))
              if url_match: urls_to_resolve.add(url_match.group(1))
                
    resolved_urls = {}
    if urls_to_resolve:
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
            future_to_url = {executor.submit(resolve_gmaps_url, url): url for url in urls_to_resolve}
            for future in concurrent.futures.as_completed(future_to_url):
                resolved_urls[future_to_url[future]] = future.result() if future.result() else (None, None)

    customers = []
    seen_ids = set()
    for idx, row in df.iterrows():
        lat, lng = None, None
        loc_url_clean = ""
        coord_source = 'UNKNOWN'
        geocode_quality = 'UNKNOWN'
        
        # Fix shifted URLs
        loc_url_raw = row.get(loc_url_col) if loc_url_col and not pd.isna(row.get(loc_url_col)) else ""
        if not loc_url_raw or 'http' not in str(loc_url_raw):
            for val in row:
                if pd.notna(val) and isinstance(val, str) and 'http' in val:
                    loc_url_raw = val
                    break
        
        if loc_url_raw:
            url_match = re.search(r'(https?://[^\s]+)', str(loc_url_raw))
            if url_match:
                loc_url_clean = url_match.group(1)
                if loc_url_clean in resolved_urls:
                    res_tuple = resolved_urls[loc_url_clean]
                    if res_tuple[0] is not None or res_tuple[1] is not None:
                        lat, lng = res_tuple
                        coord_source = 'MAPS_LINK'
                        geocode_quality = 'EXACT'
                
        if lat is None or lng is None:
            if coord_col: lat, lng = extract_lat_lng(row[coord_col])
            elif lat_col and lng_col: lat, lng = row[lat_col], row[lng_col]
            if lat is not None and lng is not None:
                coord_source = 'FILE'
                geocode_quality = 'EXACT'
                
        if lat is None or lng is None:
            address = str(row.get(address_col)) if address_col and not pd.isna(row.get(address_col)) else ""
            
            # Fix shifted Address
            if 'http' in address:
                max_l = 0
                address = ''
                for val in row:
                    if pd.notna(val) and isinstance(val, str) and 'http' not in val and len(val) > max_l:
                        max_l = len(val)
                        address = val
                        
            if lat is None and isinstance(lng, str):
                if not address or len(address) < 5:
                    address = lng
                lng = None

            if address:
                glat, glng, gqual = geocode_address_robust(str(address))
                if glat is not None and glng is not None:
                    lat, lng = glat, glng
                    geocode_quality = gqual
                    coord_source = 'GEOCODE'
                else:
                    geocode_quality = 'FAILED'
                    coord_source = 'FAILED'
            else:
                geocode_quality = 'FAILED'
                coord_source = 'FAILED'
            
        try:
            try:
                sr_id = None
                if sr_no_col and not pd.isna(row[sr_no_col]):
                    val_str = str(row[sr_no_col]).strip()
                    if val_str.endswith('.0'):
                        val_str = val_str[:-2]
                    if val_str.isdigit():
                        parsed_val = int(val_str)
                        if 0 < parsed_val < 100000000 and parsed_val not in seen_ids:
                            sr_id = parsed_val
                if sr_id is None:
                    sr_id = max(seen_ids, default=0) + 1
            except:
                sr_id = max(seen_ids, default=0) + 1

            seen_ids.add(sr_id)

            phone_val = ""
            if phone_col and not pd.isna(row.get(phone_col)):
                raw_phone = str(row.get(phone_col)).strip()
                if raw_phone.endswith('.0'):
                    raw_phone = raw_phone[:-2]
                phone_val = raw_phone

            # Never drop stops missing coordinates: preserve them with None coordinates and FAILED quality
            cust_lat = float(lat) if (lat is not None and not pd.isna(lat)) else None
            cust_lng = float(lng) if (lng is not None and not pd.isna(lng)) else None

            customers.append({
                'id': sr_id,
                'name': row.get(name_col) if name_col and not pd.isna(row.get(name_col)) else f"Customer {idx+1}",
                'phone': phone_val,
                'address': row.get(address_col) if address_col and not pd.isna(row.get(address_col)) else "",
                'location_url': loc_url_clean,
                'google_maps_url': loc_url_clean,
                'lat': cust_lat,
                'lng': cust_lng,
                'status': 'PENDING',
                'customer_status': 'ACTIVE',
                'geocode_quality': geocode_quality,
                'coord_source': coord_source,
                'is_manually_corrected': False
            })
        except Exception as add_e:
            print("Error appending customer in read_data_file:", add_e)

    # Cluster check: Only downgrade 3+ identical coordinates if derived from address GEOCODE or DEFAULT fallback
    # Multi-customer apartments whose coordinates came from FILE or MAPS_LINK must stay EXACT!
    try:
        coord_clusters = {}
        for c in customers:
            if c.get('lat') is not None and c.get('lng') is not None:
                pt_key = (round(c['lat'], 5), round(c['lng'], 5))
                coord_clusters.setdefault(pt_key, []).append(c)

        for pt_key, group in coord_clusters.items():
            if len(group) >= 3:
                for c in group:
                    if c.get('coord_source') in ('GEOCODE', 'DEFAULT'):
                        c['geocode_quality'] = 'APPROXIMATE'
    except Exception as ce:
        print("Error evaluating coordinate clusters in read_data_file:", ce)

    # F1: Outlier detection & safe conditional auto-swap (flag-only, no dropping)
    try:
        import statistics
        from geopy.distance import geodesic
        valid_pts = [(c['lat'], c['lng']) for c in customers if c.get('lat') is not None and c.get('lng') is not None and 8.0 <= c['lat'] <= 38.0 and 68.0 <= c['lng'] <= 98.0]
        if valid_pts:
            med_lat = statistics.median([p[0] for p in valid_pts])
            med_lng = statistics.median([p[1] for p in valid_pts])
            med_center = (med_lat, med_lng)
            
            for c in customers:
                clat, clng = c.get('lat'), c.get('lng')
                if clat is None or clng is None:
                    c['is_outlier'] = True
                    c['outlier_warning'] = 'Missing coordinates'
                    continue
                
                in_india = (8.0 <= clat <= 38.0) and (68.0 <= clng <= 98.0)
                # Auto-swap ONLY if swapped point is in India AND within 60 km of median
                swapped_lat, swapped_lng = clng, clat
                if (not in_india) and (8.0 <= swapped_lat <= 38.0 and 68.0 <= swapped_lng <= 98.0):
                    swapped_dist = geodesic(med_center, (swapped_lat, swapped_lng)).kilometers
                    if swapped_dist <= 60.0:
                        print(f"[AUTO-SWAP] Corrected inverted coordinates for stop {c['id']} ({c['name']}): ({clat}, {clng}) -> ({swapped_lat}, {swapped_lng}) [{swapped_dist:.1f} km from median]")
                        c['lat'] = swapped_lat
                        c['lng'] = swapped_lng
                        clat, clng = swapped_lat, swapped_lng
                        in_india = True

                dist_km = geodesic(med_center, (clat, clng)).kilometers
                if (not in_india) or dist_km > 60.0:
                    c['is_outlier'] = True
                    c['outlier_distance_km'] = round(dist_km, 1)
                    c['outlier_warning'] = f"Stop is {dist_km:.1f} km from fleet center (limit: 60 km)" if in_india else f"Stop ({clat}, {clng}) is outside India"
                    print(f"[OUTLIER DETECTED] Stop {c['id']} ({c['name']}): {c['outlier_warning']}")
    except Exception as e:
        print("Error during outlier detection in read_data_file:", e)
            
    return customers

from functools import wraps
from flask import session, redirect, url_for, request
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

def get_auth_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt='tt-auth-token-v1')

def get_token_fingerprint(user):
    """Derive token fingerprint from SHA-256 of password hash so password reset instantly invalidates old tokens."""
    import hashlib
    return hashlib.sha256((user.password_hash or '').encode('utf-8')).hexdigest()[:16]

def generate_auth_token(user):
    """
    Generates a cryptographically signed, timestamped, tamper-proof auth token.
    Contains user identity, session fingerprint, and unique per-login jti.
    """
    s = get_auth_serializer()
    return s.dumps({
        'user_id': user.id,
        'username': user.username,
        'role': user.role,
        'fp': get_token_fingerprint(user),
        'av': getattr(user, 'auth_version', 1),
        'jti': uuid.uuid4().hex
    })


def _extract_token_jti(token_str, max_age=86400):
    if not token_str:
        return None
    s = get_auth_serializer()
    try:
        data = s.loads(str(token_str).strip(), max_age=max_age)
        return data.get('jti')
    except Exception:
        return None

def verify_auth_token(token_str, max_age=86400):
    """
    Cryptographically verifies an authentication token.
    
    STRICT PRODUCTION SECURITY RULES:
    1. Unconditionally rejects raw numeric IDs or pure digit strings (predictable IDs can NEVER authenticate).
    2. Validates HMAC cryptographic signature and ensures token is within validity window (default 24h).
    3. Re-queries the live user record from the database to ensure user exists and is active.
    4. Compares session fingerprint with live password hash - automatically invalidates tokens if password changed.
    5. Checks live role - sensitive authorization decisions always use current database state.
    """
    if not token_str:
        return None
    token_str = str(token_str).strip()
    
    # Strictly reject raw integer IDs and pure digit strings
    if token_str.isdigit():
        return None

    # Cryptographically verify signed token
    s = get_auth_serializer()
    try:
        data = s.loads(token_str, max_age=max_age)
        uid = data.get('user_id')
        if not uid:
            return None
        
        # Fresh query from database - never rely on stale token payload
        user = db.session.get(User, int(uid))
        if not user or not getattr(user, 'is_active', True):
            return None

        # Check session fingerprint and auth_version: password change or Force Logout revokes tokens
        if data.get('fp') != get_token_fingerprint(user):
            return None
        if data.get('av') is not None and data.get('av') != getattr(user, 'auth_version', 1):
            return None

        # Verify current server-side role matches token claim
        if user.role != data.get('role'):
            return None

        # Check explicit per-session logout revocation
        jti = data.get('jti')
        if jti and db.session.get(RevokedToken, str(jti)) is not None:
            return None

        return user
    except (BadSignature, SignatureExpired):
        return None
    except Exception:
        return None

import threading as _threading
import time as _time

_USED_HANDOFF_NONCES = {}
_HANDOFF_LOCK = _threading.Lock()

def generate_handoff_code(user):
    """
    Generate a short-lived, single-use signed handoff code (90s TTL) for transitioning
    authenticated mobile admin identity into the embedded dashboard without placing
    long-lived tokens in URL query parameters.
    """
    s = URLSafeTimedSerializer(app.secret_key, salt='tt-iframe-handoff-v1')
    return s.dumps({
        'user_id': user.id,
        'role': user.role,
        'fp': get_token_fingerprint(user),
        'av': getattr(user, 'auth_version', 1),
        'jti': _secrets.token_hex(16)
    })

def verify_handoff_code(code_str, max_age=90, consume=True):
    """Verify a short-lived, single-use iframe handoff code against live user state."""
    if not code_str:
        return None
    code_str = str(code_str).strip()
    if code_str.isdigit():
        return None
    s = URLSafeTimedSerializer(app.secret_key, salt='tt-iframe-handoff-v1')
    try:
        data = s.loads(code_str, max_age=max_age)
        uid = data.get('user_id')
        jti = data.get('jti')
        if not uid or not jti:
            return None
        user = db.session.get(User, int(uid))
        if not user or user.role != 'ADMIN' or not getattr(user, 'is_active', True):
            return None
        if data.get('fp') != get_token_fingerprint(user):
            return None
        if data.get('av') != getattr(user, 'auth_version', 1):
            return None
        if consume:
            now = _time.time()
            with _HANDOFF_LOCK:
                # Prune expired nonces so memory stays bounded
                expired_keys = [k for k, exp in _USED_HANDOFF_NONCES.items() if exp <= now]
                for k in expired_keys:
                    _USED_HANDOFF_NONCES.pop(k, None)
                if jti in _USED_HANDOFF_NONCES:
                    return None
                _USED_HANDOFF_NONCES[jti] = now + max_age + 30
        return user
    except (BadSignature, SignatureExpired):
        return None
    except Exception:
        return None

_firebase_admin_app = None
_firebase_admin_diagnostic = {
    "status": "uninitialized",
    "stage": "not_started",
    "env_var_present": False,
    "env_var_length": 0,
    "env_var_trimmed_length": 0,
    "first_char_repr": None,
    "last_char_repr": None,
    "starts_with_brace": False,
    "ends_with_brace": False,
    "has_begin_private_key": False,
    "has_end_private_key": False,
    "looks_like_assignment": False,
    "newline_count": 0,
    "is_file_path": False,
    "file_path_exists": False,
    "json_parsed": False,
    "has_type": False,
    "type_value": None,
    "project_id_match": False,
    "project_id_found": None,
    "has_client_email": False,
    "has_private_key": False,
    "private_key_length": 0,
    "cert_created": False,
    "app_initialized": False,
    "error_class": None,
    "error_message": None
}

def get_firebase_admin_diagnostic():
    global _firebase_admin_diagnostic
    return dict(_firebase_admin_diagnostic)

def get_firebase_admin_app():
    global _firebase_admin_app, _firebase_admin_diagnostic
    if _firebase_admin_app is not None:
        _firebase_admin_diagnostic["status"] = "initialized"
        _firebase_admin_diagnostic["app_initialized"] = True
        return _firebase_admin_app
        
    try:
        import firebase_admin
        from firebase_admin import credentials
    except ImportError as e:
        _firebase_admin_diagnostic["status"] = "failed"
        _firebase_admin_diagnostic["stage"] = "import_failed"
        _firebase_admin_diagnostic["error_class"] = type(e).__name__
        _firebase_admin_diagnostic["error_message"] = "firebase_admin package not installed"
        app.logger.warning("firebase_admin package not installed")
        return None
        
    if firebase_admin._apps:
        _firebase_admin_app = firebase_admin.get_app()
        _firebase_admin_diagnostic["status"] = "initialized"
        _firebase_admin_diagnostic["stage"] = "already_initialized"
        _firebase_admin_diagnostic["app_initialized"] = True
        return _firebase_admin_app
        
    is_prod = bool(not app.config.get('TESTING') and (os.environ.get('RENDER') or os.environ.get('DATABASE_URL') or os.environ.get('FLASK_ENV') == 'production' or os.environ.get('ENV') == 'production'))
    raw_cred = os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON')
    _firebase_admin_diagnostic["stage"] = "checking_env_var"
    _firebase_admin_diagnostic["env_var_present"] = bool(raw_cred and raw_cred.strip())
    _firebase_admin_diagnostic["env_var_length"] = len(raw_cred) if raw_cred else 0
    
    if raw_cred and raw_cred.strip():
        s = raw_cred.strip()
        _firebase_admin_diagnostic["env_var_trimmed_length"] = len(s)
        _firebase_admin_diagnostic["first_char_repr"] = repr(s[0]) if s else None
        _firebase_admin_diagnostic["last_char_repr"] = repr(s[-1]) if s else None
        _firebase_admin_diagnostic["starts_with_brace"] = s.startswith('{')
        _firebase_admin_diagnostic["ends_with_brace"] = s.endswith('}')
        _firebase_admin_diagnostic["has_begin_private_key"] = ('BEGIN PRIVATE KEY' in s)
        _firebase_admin_diagnostic["has_end_private_key"] = ('END PRIVATE KEY' in s)
        _firebase_admin_diagnostic["newline_count"] = s.count('\n')
        
        # Check if user entered key assignment e.g. FIREBASE_SERVICE_ACCOUNT_JSON={...} or export ...
        if s.startswith('export '):
            s = s[7:].strip()
        if '=' in s[:45]:
            _firebase_admin_diagnostic["looks_like_assignment"] = True
            parts = s.split('=', 1)
            candidate = parts[1].strip()
            if candidate.startswith(('{', "'", '"', '/')):
                s = candidate

        # Check if user entered a file path instead of raw JSON
        if s.endswith('.json') or os.path.exists(s) or s.startswith('/etc/secrets/') or (len(s) > 1 and s[1] == ':'):
            _firebase_admin_diagnostic["is_file_path"] = True
            _firebase_admin_diagnostic["file_path_exists"] = os.path.exists(s)
            if os.path.exists(s):
                try:
                    with open(s, 'r', encoding='utf-8') as f:
                        s = f.read().strip()
                except Exception as fe:
                    _firebase_admin_diagnostic["error_class"] = type(fe).__name__
                    _firebase_admin_diagnostic["error_message"] = f"Failed to read file path: {fe}"
                    
        # Check if wrapped in outer single quotes: '{"type": ...}'
        if s.startswith("'") and s.endswith("'"):
            s = s[1:-1].strip()
            
        cred_dict = None
        try:
            cred_dict = json.loads(s)
            if isinstance(cred_dict, str):
                cred_dict = json.loads(cred_dict)
            _firebase_admin_diagnostic["json_parsed"] = isinstance(cred_dict, dict)
        except Exception as je:
            _firebase_admin_diagnostic["status"] = "failed"
            _firebase_admin_diagnostic["stage"] = "json_parse_failed"
            _firebase_admin_diagnostic["error_class"] = type(je).__name__
            _firebase_admin_diagnostic["error_message"] = f"JSON decode error: {je}"
            app.logger.error(f"Error parsing FIREBASE_SERVICE_ACCOUNT_JSON: {je}")
            
        if isinstance(cred_dict, dict):
            _firebase_admin_diagnostic["has_type"] = bool(cred_dict.get('type'))
            _firebase_admin_diagnostic["type_value"] = str(cred_dict.get('type'))
            pid = cred_dict.get('project_id')
            _firebase_admin_diagnostic["project_id_found"] = str(pid) if pid else None
            _firebase_admin_diagnostic["project_id_match"] = (pid == 'wasteroutelive')
            _firebase_admin_diagnostic["has_client_email"] = bool(cred_dict.get('client_email'))
            pk = cred_dict.get('private_key')
            _firebase_admin_diagnostic["has_private_key"] = bool(pk)
            _firebase_admin_diagnostic["private_key_length"] = len(pk) if pk else 0
            
            if pid != 'wasteroutelive':
                _firebase_admin_diagnostic["status"] = "failed"
                _firebase_admin_diagnostic["stage"] = "project_id_mismatch"
                _firebase_admin_diagnostic["error_message"] = f"Project ID '{pid}' does not match required 'wasteroutelive'"
                app.logger.error(f"Firebase Admin initialization failed: project_id mismatch ('{pid}' != 'wasteroutelive')")
                if is_prod:
                    return None
            else:
                # Normalize private key newlines if escaped
                if pk and isinstance(pk, str) and '\\n' in pk and '\n' not in pk:
                    cred_dict['private_key'] = pk.replace('\\n', '\n')
                    
                try:
                    cred = credentials.Certificate(cred_dict)
                    _firebase_admin_diagnostic["cert_created"] = True
                except Exception as ce:
                    _firebase_admin_diagnostic["status"] = "failed"
                    _firebase_admin_diagnostic["stage"] = "cert_creation_failed"
                    _firebase_admin_diagnostic["error_class"] = type(ce).__name__
                    _firebase_admin_diagnostic["error_message"] = f"Certificate error: {ce}"
                    app.logger.error(f"Error creating Certificate from FIREBASE_SERVICE_ACCOUNT_JSON: {ce}")
                    if is_prod:
                        return None
                        
                if _firebase_admin_diagnostic["cert_created"]:
                    try:
                        _firebase_admin_app = firebase_admin.initialize_app(cred)
                        _firebase_admin_diagnostic["status"] = "initialized"
                        _firebase_admin_diagnostic["stage"] = "initialized_from_env_json"
                        _firebase_admin_diagnostic["app_initialized"] = True
                        app.logger.info("Firebase Admin successfully initialized from FIREBASE_SERVICE_ACCOUNT_JSON for project wasteroutelive")
                        return _firebase_admin_app
                    except Exception as ie:
                        _firebase_admin_diagnostic["status"] = "failed"
                        _firebase_admin_diagnostic["stage"] = "initialize_app_failed"
                        _firebase_admin_diagnostic["error_class"] = type(ie).__name__
                        _firebase_admin_diagnostic["error_message"] = f"Initialize app error: {ie}"
                        app.logger.error(f"Error initializing Firebase Admin app: {ie}")
                        if is_prod:
                            return None

    # Check potential secret file paths
    file_candidates = [
        os.environ.get('FIREBASE_SERVICE_ACCOUNT_PATH'),
        os.environ.get('GOOGLE_APPLICATION_CREDENTIALS'),
        '/etc/secrets/FIREBASE_SERVICE_ACCOUNT_JSON',
        '/etc/secrets/FIREBASE_SERVICE_ACCOUNT_JSON.json',
        '/etc/secrets/serviceAccountKey.json',
        os.path.join(os.path.dirname(__file__), 'serviceAccountKey.json')
    ]
    for spath in file_candidates:
        if spath and os.path.exists(spath):
            try:
                with open(spath, 'r', encoding='utf-8') as f:
                    cdata = json.load(f)
                pid = cdata.get('project_id')
                if pid == 'wasteroutelive':
                    cred = credentials.Certificate(spath)
                    _firebase_admin_app = firebase_admin.initialize_app(cred)
                    _firebase_admin_diagnostic["status"] = "initialized"
                    _firebase_admin_diagnostic["stage"] = f"initialized_from_file:{os.path.basename(spath)}"
                    _firebase_admin_diagnostic["app_initialized"] = True
                    app.logger.info(f"Firebase Admin initialized from {spath} for project wasteroutelive")
                    return _firebase_admin_app
            except Exception as fe:
                app.logger.error(f"Error initializing Firebase Admin from {spath}: {fe}")

    # Production gate: Fail closed if no valid service account is provided in production
    if is_prod:
        _firebase_admin_diagnostic["status"] = "failed"
        _firebase_admin_diagnostic["stage"] = "fail_closed_in_production"
        if not _firebase_admin_diagnostic["error_message"]:
            _firebase_admin_diagnostic["error_message"] = "Missing or invalid Firebase service account credentials. Ephemeral key fallback is strictly forbidden in production."
        app.logger.critical("PRODUCTION ERROR: Missing or invalid Firebase service account credentials. Ephemeral key fallback is strictly forbidden in production. Failing closed.")
        return None
            
    # Ephemeral RSA certificate ONLY for local development / testing environments
    try:
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.hazmat.primitives import serialization
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption()
        ).decode('utf-8')
        ephemeral_sa = {
            'type': 'service_account',
            'project_id': 'wasteroutelive',
            'private_key_id': 'ephemeral_dev_key',
            'private_key': pem,
            'client_email': 'firebase-adminsdk-live@wasteroutelive.iam.gserviceaccount.com',
            'client_id': '100000000000000000000',
            'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
            'token_uri': 'https://oauth2.googleapis.com/token'
        }
        cred = credentials.Certificate(ephemeral_sa)
        _firebase_admin_app = firebase_admin.initialize_app(cred)
        app.logger.info("Firebase Admin initialized with ephemeral RSA development certificate (dev/test environment only)")
        return _firebase_admin_app
    except Exception as e:
        app.logger.error(f"Failed to initialize fallback Firebase Admin app: {e}")
        return None

def create_firebase_custom_token(user):
    """
    Generates a cryptographically signed Firebase Custom Token containing verified server-side claims.
    Never trusts client-supplied parameters - always derives claims directly from the authenticated User database record.
    """
    if not user or not getattr(user, 'is_active', True):
        raise ValueError("Unauthorized or inactive user account")

    admin_app = get_firebase_admin_app()
    if not admin_app:
        return None, {}

    from firebase_admin import auth as fb_auth

    role_upper = (getattr(user, 'role', '') or '').strip().upper()
    uid = f"user_{user.id}"
    claims = {}
    if role_upper == 'ADMIN':
        claims['role'] = 'ADMIN'
        claims['admin_id'] = str(user.id)
    elif role_upper == 'DRIVER':
        claims['role'] = 'DRIVER'
        claims['driver_id'] = str(user.id)
        # Token issuance must NEVER auto-assign an unassigned driver
        claims['truck_id'] = str(user.truck_id) if user.truck_id is not None else None
    else:
        raise ValueError(f"Unauthorized role '{user.role}' for Firebase access")

    token_bytes = fb_auth.create_custom_token(uid, developer_claims=claims, app=admin_app)
    token_str = token_bytes.decode('utf-8') if isinstance(token_bytes, bytes) else token_bytes
    return token_str, claims

import os
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from sqlalchemy import text

assignment_sync_lock = threading.RLock()

class CrossProcessFileLock:
    """
    Robust cross-process file lock for SQLite database coordination.
    Uses msvcrt on Windows and fcntl on Linux/Unix.
    """
    def __init__(self, lock_path=None, timeout=10.0):
        if not lock_path:
            db_uri = app.config.get('SQLALCHEMY_DATABASE_URI', '')
            if 'sqlite:///' in db_uri:
                clean_path = db_uri.replace('sqlite:///', '')
                lock_path = clean_path + '.sync.lock'
            else:
                base_dir = os.path.dirname(os.path.abspath(__file__))
                lock_path = os.path.join(base_dir, 'instance', 'assignment_sync.lock')
        self.lock_path = lock_path
        self.timeout = timeout
        self.fd = None

    def acquire(self):
        start = time.time()
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self.lock_path)), exist_ok=True)
            self.fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR)
        except Exception:
            return False
        while True:
            try:
                if sys.platform == 'win32':
                    import msvcrt
                    msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except (BlockingIOError, PermissionError, OSError):
                if time.time() - start >= self.timeout:
                    app.logger.warning(f"Timeout waiting for cross-process lock on {self.lock_path}")
                    break
                time.sleep(0.02)
        return False

    def release(self):
        if self.fd is not None:
            try:
                if sys.platform == 'win32':
                    import msvcrt
                    try:
                        msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                try:
                    os.close(self.fd)
                except OSError:
                    pass
                self.fd = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()

@contextmanager
def assignment_coordination_guard():
    """
    Unified cross-thread and cross-process coordination guard for driver assignment mutations.
    Acquires local process RLock, OS-level cross-process file lock, and database advisory lock.
    """
    with assignment_sync_lock:
        with CrossProcessFileLock():
            is_postgres = False
            try:
                bind = db.session.get_bind()
                if bind and 'postgres' in bind.dialect.name.lower():
                    is_postgres = True
                    db.session.execute(text("SELECT pg_advisory_lock(hashtext('assignment_sync_guard'))"))
            except Exception as e:
                app.logger.debug(f"Advisory lock check notice: {e}")

            try:
                yield
            finally:
                if is_postgres:
                    try:
                        db.session.execute(text("SELECT pg_advisory_unlock(hashtext('assignment_sync_guard'))"))
                    except Exception as e:
                        app.logger.debug(f"Advisory unlock notice: {e}")

def allocate_next_assignment_revision():
    """
    Atomically allocates the next monotonically increasing assignment sequence revision.
    Guarantees strict global monotonicity across assignment_global_sequence, users,
    driver_lifecycle_ledger, and assignment_outbox.
    Reuses active db.session if it has pending uncommitted mutations to prevent SQLite self-deadlock,
    otherwise uses short-lived committed direct connection to avoid leaving uncommitted transactions.
    FAILS CLOSED if database allocation fails — NEVER returns a fabricated timestamp revision.
    """
    with assignment_sync_lock:
        last_alloc_err = None

        has_pending_tx = False
        try:
            if db.session and (bool(db.session.dirty) or bool(db.session.new) or bool(db.session.deleted)):
                has_pending_tx = True
        except Exception:
            pass

        def _get_max_existing_rev(session_or_conn):
            try:
                sql = text("""
                    SELECT MAX(m) FROM (
                        SELECT COALESCE(MAX(current_revision), 0) AS m FROM assignment_global_sequence
                        UNION ALL
                        SELECT COALESCE(MAX(assignment_revision), 0) AS m FROM users
                        UNION ALL
                        SELECT COALESCE(MAX(last_revision), 0) AS m FROM driver_lifecycle_ledger
                        UNION ALL
                        SELECT COALESCE(MAX(revision), 0) AS m FROM assignment_outbox
                    )
                """)
                res = session_or_conn.execute(sql).scalar()
                return int(res) if res is not None else 0
            except Exception:
                return 0

        # 1. If db.session has pending mutations, use it to avoid SQLite write lock self-deadlock
        if has_pending_tx:
            try:
                max_observed = _get_max_existing_rev(db.session)
                next_rev = max_observed + 1
                db.session.execute(text("UPDATE assignment_global_sequence SET current_revision = :rev WHERE id = 1"), {"rev": int(next_rev)})
                return next_rev
            except Exception as e:
                last_alloc_err = e

        # 2. Standard path: independent short-lived committed connection
        try:
            with db.engine.connect() as conn:
                max_observed = _get_max_existing_rev(conn)
                next_rev = max_observed + 1
                conn.execute(text("UPDATE assignment_global_sequence SET current_revision = :rev WHERE id = 1"), {"rev": int(next_rev)})
                conn.commit()
                return next_rev
        except Exception as e:
            last_alloc_err = e

        app.logger.critical(f"FATAL: Database assignment sequence allocation failure: {last_alloc_err}")
        raise RuntimeError(f"Database assignment sequence allocation failure: {last_alloc_err}")

def set_driver_rtdb_assignment_conditional(driver_id, truck_id=None, generation_id=None, revision=None, retries=2, timeout=4):
    """
    Conditional ETag mutation helper for /driver_assignments/{driver_id}.
    Guarantees:
    1. Authority & lifecycle validation before network calls and re-verified on every retry attempt.
    2. Mandatory valid ETag and If-Match conditional update matching current node ETag.
    3. Rejection of unexpected GET status codes (500, 502, 503, etc.) - fails closed without mutation.
    4. Rejection of missing/empty ETags - fails closed without unconditioned mutation.
    5. Immediate terminal abort on HTTP 412 (never fetches fresh ETag to overwrite newer state).
    6. Revalidation of authoritative SQLite state before any retry to prevent stale overwrites.
    7. Idempotent early-return if node already matches desired state.
    """
    if app.config.get('MOCK_FIREBASE_RTDB_FAILURE'):
        return False, app.config.get('MOCK_FIREBASE_RTDB_FAILURE')
    if app.config.get('MOCK_FIREBASE_RTDB_SUCCESS', False):
        return True, "OK"

    did = int(driver_id)
    target_val = int(truck_id) if truck_id is not None else None

    # 1. Authority and lifecycle checks
    if generation_id:
        led = DriverLifecycleLedger.query.filter_by(generation_id=generation_id).first()
        if led:
            if target_val is not None and not led.is_active:
                return False, f"REJECTED_LIFECYCLE_INACTIVE: Driver generation {generation_id} is deleted."
            if revision is not None and led.last_revision and led.last_revision > revision:
                return False, f"REJECTED_STALE_REVISION: Ledger revision {led.last_revision} > incoming {revision}."

    driver = db.session.get(User, did)
    if driver and driver.role == 'DRIVER':
        if generation_id and driver.generation_id and driver.generation_id != generation_id:
            return False, f"REJECTED_GENERATION_MISMATCH: Authoritative driver generation is {driver.generation_id}, not {generation_id}."
        if revision is not None and driver.assignment_revision and driver.assignment_revision > revision:
            return False, f"REJECTED_STALE_REVISION: Driver revision {driver.assignment_revision} > incoming {revision}."
    elif driver and driver.role != 'DRIVER':
        return False, f"REJECTED_ROLE: User {did} is not a driver."

    id_token = get_firebase_token()
    if not id_token:
        return False, "No Firebase admin token available"
    firebase_url = get_firebase_rtdb_url()
    node_url = f"{firebase_url}/driver_assignments/{did}.json"

    import requests
    import time

    last_err = "Unknown error"
    for attempt in range(retries + 1):
        # On retry attempts, revalidate authoritative SQLite state to prevent ambiguous timeout stale overwrites
        if attempt > 0:
            try:
                db.session.expire_all()
                if generation_id:
                    led_retry = DriverLifecycleLedger.query.filter_by(generation_id=generation_id).first()
                    if led_retry:
                        if target_val is not None and not led_retry.is_active:
                            return False, f"REJECTED_LIFECYCLE_INACTIVE_ON_RETRY: Driver generation {generation_id} is deleted."
                        if revision is not None and led_retry.last_revision and led_retry.last_revision > revision:
                            return False, f"REJECTED_STALE_REVISION_ON_RETRY: Ledger revision {led_retry.last_revision} > incoming {revision}."

                driver_retry = db.session.get(User, did)
                if driver_retry and driver_retry.role == 'DRIVER':
                    if generation_id and driver_retry.generation_id and driver_retry.generation_id != generation_id:
                        return False, f"REJECTED_GENERATION_MISMATCH_ON_RETRY: Driver generation is {driver_retry.generation_id}, not {generation_id}."
                    if revision is not None and driver_retry.assignment_revision and driver_retry.assignment_revision > revision:
                        return False, f"REJECTED_STALE_REVISION_ON_RETRY: Driver revision {driver_retry.assignment_revision} > incoming {revision}."
                elif driver_retry and driver_retry.role != 'DRIVER':
                    return False, f"REJECTED_ROLE_ON_RETRY: User {did} is not a driver."
            except Exception as _reval_err:
                app.logger.warning(f"Notice during retry authority revalidation for driver {did}: {_reval_err}")

        try:
            # Fetch current node state and ETag (X-Firebase-ETag: true is required by Firebase RTDB to return ETag)
            get_headers = {'X-Firebase-ETag': 'true'}
            get_resp = requests.get(f"{node_url}?{get_firebase_auth_param(id_token)}", headers=get_headers, timeout=timeout)
            etag = None
            if get_resp.status_code == 200:
                current_val = get_resp.json()
                etag = get_resp.headers.get('ETag') or get_resp.headers.get('etag')
                if current_val == target_val:
                    return True, "OK"
            elif get_resp.status_code == 404:
                if target_val is None:
                    return True, "OK"
                etag = get_resp.headers.get('ETag') or get_resp.headers.get('etag')
            else:
                # Unexpected GET status code (500, 502, 503, 401, etc.) - FAIL CLOSED
                last_err = f"UNEXPECTED_GET_STATUS_{get_resp.status_code}: {get_resp.text[:100]}"
                if attempt < retries:
                    time.sleep(0.05 * (2 ** attempt))
                    continue
                return False, last_err

            # Strictly require valid non-empty ETag for all conditional mutations
            if not etag or not str(etag).strip():
                last_err = "MISSING_ETAG_PRECONDITION_UNSATISFIABLE: Firebase GET returned no valid ETag header"
                if attempt < retries:
                    time.sleep(0.05 * (2 ** attempt))
                    continue
                return False, last_err

            headers = {'if-match': str(etag).strip()}

            if target_val is not None:
                res = requests.put(f"{node_url}?{get_firebase_auth_param(id_token)}", json=target_val, headers=headers, timeout=timeout)
            else:
                res = requests.delete(f"{node_url}?{get_firebase_auth_param(id_token)}", headers=headers, timeout=timeout)

            if res.status_code in (200, 204):
                if generation_id and revision is not None:
                    try:
                        led = DriverLifecycleLedger.query.filter_by(generation_id=generation_id).first()
                        if led:
                            led.last_revision = max(led.last_revision or 0, revision)
                        d_obj = db.session.get(User, did)
                        if d_obj and d_obj.generation_id == generation_id:
                            d_obj.assignment_revision = max(d_obj.assignment_revision or 0, revision)
                        db.session.commit()
                    except Exception:
                        pass
                return True, "OK"

            if res.status_code == 412:
                # Precondition failed: another operation committed newer state. TERMINAL ABORT.
                return False, "CONFLICT_412_PRECONDITION_FAILED"

            if res.status_code in (401, 403):
                return False, f"AUTH_ERROR_HTTP_{res.status_code}"

            last_err = f"Firebase RTDB returned HTTP {res.status_code}"
        except Exception as e:
            last_err = str(e)

        if attempt < retries:
            time.sleep(0.05 * (2 ** attempt))

    app.logger.warning(f"Failed conditional RTDB assignment for driver {did} to {target_val}: {last_err}")
    return False, last_err

def set_driver_rtdb_assignment(driver_id, truck_id=None, retries=2, timeout=4, generation_id=None, revision=None):
    """
    Synchronizes an authoritative driver assignment to Firebase RTDB /driver_assignments/{driver_id}.
    Routes to set_driver_rtdb_assignment_conditional with monotonic sequence revision
    and immutable generation verification.
    """
    did = int(driver_id)
    try:
        driver = db.session.get(User, did)
        led = None
        if driver and driver.generation_id:
            led = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first()
        if not led:
            led = DriverLifecycleLedger.query.filter_by(driver_id=did).order_by(DriverLifecycleLedger.created_at.desc()).first()

        generation_id = generation_id or (driver.generation_id if driver else (led.generation_id if led else None))

        effective_rev = max(
            driver.assignment_revision or 0 if driver else 0,
            led.last_revision or 0 if led else 0,
            revision or 0
        )
        if revision is None or revision < effective_rev:
            revision = effective_rev
    except Exception:
        pass
    return set_driver_rtdb_assignment_conditional(
        driver_id=did,
        truck_id=truck_id,
        generation_id=generation_id,
        revision=revision,
        retries=retries,
        timeout=timeout
    )

def _get_pending_rtdb_sync_dict(meta):
    if not meta or not meta.value:
        return {}
    try:
        import json
        data = json.loads(meta.value)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def stage_assignment_intent(op_id, mutation_type, affected_drivers_map, commit=False):
    """
    Persists durable operation intent in SQLite before any external Firebase call.
    affected_drivers_map: dict of str(driver_id) -> {
        'old_truck': int or None,
        'target_truck': int or None,
        'action': 'GRANT' | 'REVOKE' | 'DELETE' | 'CREATE',
        'generation_id': str (optional),
        'revision': int (optional)
    }
    """
    try:
        import json
        for did_raw, details in affected_drivers_map.items():
            did = int(did_raw)
            old_truck = details.get('old_truck')
            target_truck = details.get('target_truck')
            action = details.get('action')
            gen_id = details.get('generation_id')
            rev = details.get('revision') or 0

            if not gen_id:
                d = db.session.get(User, did)
                if d:
                    gen_id = d.generation_id

            outbox = AssignmentOutbox.query.filter_by(driver_id=did).order_by(AssignmentOutbox.revision.desc()).first()
            if not outbox:
                outbox = AssignmentOutbox(
                    op_id=op_id,
                    driver_id=did,
                    generation_id=gen_id,
                    revision=rev,
                    target_truck=target_truck,
                    previous_truck=old_truck,
                    mutation_type=mutation_type,
                    action=action,
                    affected_drivers_json=json.dumps(affected_drivers_map),
                    status='PREPARED',
                    version=1,
                    last_error=None
                )
                db.session.add(outbox)
            else:
                if rev and outbox.revision:
                    if outbox.revision > rev:
                        app.logger.warning(f"Skipping outbox staging for driver {did}: existing revision {outbox.revision} > incoming {rev}")
                        continue
                    if outbox.revision == rev and outbox.op_id and outbox.op_id != op_id:
                        app.logger.warning(f"Skipping outbox staging for driver {did}: revision {rev} conflict between {outbox.op_id} and {op_id}")
                        continue
                if gen_id and outbox.generation_id and outbox.generation_id != gen_id:
                    app.logger.warning(f"Skipping outbox staging for driver {did}: generation conflict {outbox.generation_id} vs {gen_id}")
                    continue
                current_ver = outbox.version or 1
                outbox.op_id = op_id
                if gen_id:
                    outbox.generation_id = gen_id
                if rev:
                    outbox.revision = rev
                outbox.target_truck = target_truck
                outbox.previous_truck = old_truck
                outbox.mutation_type = mutation_type
                outbox.action = action
                outbox.affected_drivers_json = json.dumps(affected_drivers_map)
                outbox.status = 'PREPARED'
                outbox.version = current_ver + 1
                outbox.last_error = None
        
        meta = Metadata.query.filter_by(key='pending_rtdb_sync').first()
        pending = _get_pending_rtdb_sync_dict(meta)
        for did_raw, details in affected_drivers_map.items():
            pending[str(did_raw)] = details.get('target_truck')
        if not meta:
            meta = Metadata(key='pending_rtdb_sync', value=json.dumps(pending))
            db.session.add(meta)
        else:
            meta.value = json.dumps(pending)

        if commit:
            db.session.commit()
        return True, "OK"
    except Exception as e:
        app.logger.warning(f"Error staging assignment intent {op_id}: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass
        return False, str(e)

def update_assignment_intent_status(op_id, new_status, driver_id=None, last_error=None, commit=True, generation_id=None, revision=None):
    """
    Transitions intent state: PREPARED -> REVOKED -> COMMITTED -> RESOLVED (or FAILED/PENDING).
    Guarded by op_id, optional generation_id, and optional revision check.
    """
    try:
        q = AssignmentOutbox.query.filter_by(op_id=op_id)
        if driver_id is not None:
            q = q.filter_by(driver_id=int(driver_id))
        if generation_id is not None:
            q = q.filter_by(generation_id=generation_id)
        if revision is not None:
            q = q.filter(AssignmentOutbox.revision <= revision)
        records = q.all()
        if not records:
            return False, f"No records found for op_id {op_id}"
        
        for rec in records:
            rec.status = new_status
            if last_error is not None:
                rec.last_error = str(last_error)
        
        if commit:
            db.session.commit()
        return True, "OK"
    except Exception as e:
        app.logger.warning(f"Error updating assignment intent status for op_id {op_id}: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass
        return False, str(e)

def complete_assignment_intent(op_id, driver_id=None, version=None, generation_id=None, revision=None, commit=True):
    """
    Marks an intent as RESOLVED and prunes it from the active outbox.
    Protected by op_id and optional version, generation_id, and revision guards.
    """
    try:
        import json
        q = AssignmentOutbox.query.filter_by(op_id=op_id)
        if driver_id is not None:
            q = q.filter_by(driver_id=int(driver_id))
        if version is not None:
            q = q.filter_by(version=int(version))
        if generation_id is not None:
            q = q.filter_by(generation_id=generation_id)
        if revision is not None:
            q = q.filter(AssignmentOutbox.revision <= revision)
        records = q.all()
        if not records:
            return False, f"No matching records for op_id {op_id}"
        
        meta = Metadata.query.filter_by(key='pending_rtdb_sync').first()
        pending = _get_pending_rtdb_sync_dict(meta)

        for rec in records:
            did_str = str(rec.driver_id)
            if did_str in pending:
                del pending[did_str]
            db.session.delete(rec)
            
        if meta:
            meta.value = json.dumps(pending)

        if commit:
            db.session.commit()
        return True, "OK"
    except Exception as e:
        app.logger.warning(f"Error completing assignment intent for op_id {op_id}: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass
        return False, str(e)

def record_pending_rtdb_assignment(driver_id, truck_id, last_error=None, commit=True, op_id=None, status='PENDING', generation_id=None, revision=None, action=None):
    """
    Records an unconfirmed assignment in AssignmentOutbox and Metadata for crash recovery
    and background reconciliation. Backward-compatible wrapper with monotonic revision guards.
    """
    try:
        import json
        did = int(driver_id)
        target = int(truck_id) if truck_id is not None else None

        outbox = AssignmentOutbox.query.filter_by(driver_id=did).order_by(AssignmentOutbox.revision.desc()).first()
        if not generation_id:
            d = db.session.get(User, did)
            if d and d.generation_id:
                generation_id = d.generation_id
            elif outbox and outbox.generation_id:
                generation_id = outbox.generation_id

        if revision is None and outbox and outbox.revision:
            revision = (outbox.revision or 0) + 1

        if outbox:
            if revision is not None and outbox.revision:
                if outbox.revision > revision:
                    return False, f"Stale revision {revision} rejected (current outbox is {outbox.revision})"
                if outbox.revision == revision and op_id and outbox.op_id and outbox.op_id != op_id:
                    return False, f"CONFLICTING_OPERATION_REVISION: Revision {revision} already registered by op_id {outbox.op_id}"
            if generation_id and outbox.generation_id and outbox.generation_id != generation_id:
                return False, f"Mismatched generation {generation_id} rejected (current outbox is {outbox.generation_id})"

        if not outbox:
            current_op = op_id or uuid.uuid4().hex
            if not generation_id:
                d = db.session.get(User, did)
                if d:
                    generation_id = d.generation_id
            outbox = AssignmentOutbox(
                op_id=current_op,
                driver_id=did,
                generation_id=generation_id,
                revision=revision or 0,
                target_truck=target,
                action=action,
                status=status,
                version=1,
                last_error=str(last_error) if last_error else None
            )
            db.session.add(outbox)
        else:
            if op_id:
                outbox.op_id = op_id
            if generation_id:
                outbox.generation_id = generation_id
            if revision is not None:
                outbox.revision = max(outbox.revision or 0, revision)
            if action:
                outbox.action = action
            outbox.target_truck = target
            outbox.status = status
            outbox.version = (outbox.version or 1) + 1
            if last_error:
                outbox.last_error = str(last_error)

        meta = Metadata.query.filter_by(key='pending_rtdb_sync').first()
        pending = _get_pending_rtdb_sync_dict(meta)
        pending[str(did)] = target
        if not meta:
            meta = Metadata(key='pending_rtdb_sync', value=json.dumps(pending))
            db.session.add(meta)
        else:
            meta.value = json.dumps(pending)

        if commit:
            db.session.commit()
        return True, "OK"
    except Exception as e:
        app.logger.warning(f"Error recording pending RTDB sync for driver {driver_id}: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass
        return False, str(e)

def clear_pending_rtdb_assignment(driver_id, commit=True, op_id=None, version=None, generation_id=None, revision=None):
    """
    Clears a resolved assignment from AssignmentOutbox and Metadata.
    Guarded by op_id, version, generation_id, and revision checks.
    """
    try:
        import json
        did = int(driver_id)

        outbox = AssignmentOutbox.query.filter_by(driver_id=did).first()
        if outbox:
            if op_id and outbox.op_id != op_id:
                return False, f"Stale op_id {op_id} ignored (current is {outbox.op_id})"
            if version and outbox.version != version:
                return False, f"Stale version {version} ignored (current is {outbox.version})"
            if generation_id and outbox.generation_id and outbox.generation_id != generation_id:
                return False, f"Stale generation_id {generation_id} ignored (current is {outbox.generation_id})"
            if revision is not None and outbox.revision and outbox.revision > revision:
                return False, f"Stale revision {revision} ignored (current is {outbox.revision})"
            db.session.delete(outbox)

        meta = Metadata.query.filter_by(key='pending_rtdb_sync').first()
        if meta and meta.value:
            pending = _get_pending_rtdb_sync_dict(meta)
            if str(did) in pending:
                del pending[str(did)]
                meta.value = json.dumps(pending)

        if commit:
            db.session.commit()
        return True, "OK"
    except Exception as e:
        app.logger.warning(f"Error clearing pending RTDB sync for driver {driver_id}: {e}")
        try:
            db.session.rollback()
        except Exception:
            pass
        return False, str(e)

def reconcile_pending_rtdb_assignments():
    """
    Safely flushes unconfirmed driver assignments to Firebase RTDB using conditional ETag writes.
    Serialized with assignment_coordination_guard.
    """
    with assignment_coordination_guard():
        try:
            import json
            pending_driver_ids = set()
            outbox_map = {}

            try:
                outbox_records = AssignmentOutbox.query.filter(AssignmentOutbox.status != 'RESOLVED').all()
                for rec in outbox_records:
                    pending_driver_ids.add(rec.driver_id)
                    outbox_map[rec.driver_id] = rec
            except Exception:
                pass

            meta = Metadata.query.filter_by(key='pending_rtdb_sync').first()
            if meta and meta.value:
                try:
                    pending_json = json.loads(meta.value)
                    for did_str in pending_json.keys():
                        try:
                            pending_driver_ids.add(int(did_str))
                        except (ValueError, TypeError):
                            pass
                except Exception:
                    pass

            if not pending_driver_ids:
                return 0, 0

            resolved_ids = []
            for did in list(pending_driver_ids):
                driver = db.session.get(User, did)
                rec = outbox_map.get(did)

                if not driver or driver.role != 'DRIVER':
                    target_truck = None
                    led = DriverLifecycleLedger.query.filter_by(driver_id=did).order_by(DriverLifecycleLedger.created_at.desc()).first()
                    gen_id = led.generation_id if led else (rec.generation_id if rec else None)
                    current_rev = led.last_revision if led else (rec.revision if rec else 0)
                else:
                    target_truck = driver.truck_id
                    led = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first() if driver.generation_id else None
                    gen_id = driver.generation_id
                    current_rev = max(driver.assignment_revision or 0, led.last_revision or 0 if led else 0)
                    if driver.assignment_revision != current_rev or (led and led.last_revision != current_rev):
                        driver.assignment_revision = current_rev
                        if led:
                            led.last_revision = current_rev
                        try:
                            db.session.commit()
                        except Exception:
                            db.session.rollback()

                # If this outbox entry was recorded for a revision strictly less than the current authoritative revision,
                # it has already been superseded by a newer operation and should be pruned immediately
                if rec and rec.revision and current_rev and rec.revision < current_rev:
                    app.logger.info(f"Outbox record for driver {did} (rev {rec.revision}) is superseded by current revision {current_rev}. Pruning.")
                    resolved_ids.append(did)
                    continue

                ok, err = set_driver_rtdb_assignment(did, target_truck, retries=1)
                if ok:
                    resolved_ids.append(did)
                else:
                    app.logger.warning(f"Reconciliation failed to sync driver {did} to {target_truck}: {err}")
                    if "REJECTED_STALE_REVISION" in str(err) or "CONFLICT_412" in str(err) or "REJECTED_LIFECYCLE_INACTIVE" in str(err):
                        app.logger.info(f"Outbox entry for driver {did} was superseded ({err}). Marking resolved.")
                        resolved_ids.append(did)
                    else:
                        try:
                            if rec:
                                rec.last_error = str(err)
                                rec.status = 'FAILED'
                                db.session.commit()
                        except Exception:
                            db.session.rollback()

            if resolved_ids:
                try:
                    for did in resolved_ids:
                        rec = outbox_map.get(did)
                        if rec:
                            db.session.delete(rec)

                    meta = Metadata.query.filter_by(key='pending_rtdb_sync').first()
                    if meta and meta.value:
                        current_pending = _get_pending_rtdb_sync_dict(meta)
                        for did in resolved_ids:
                            current_pending.pop(str(did), None)
                        meta.value = json.dumps(current_pending)

                    db.session.commit()
                except Exception as e:
                    db.session.rollback()
                    app.logger.error(f"Failed to commit resolved outbox records: {e}")

                remaining = len(pending_driver_ids) - len(resolved_ids)
                return len(resolved_ids), remaining

            return 0, len(pending_driver_ids)
        except Exception as e:
            app.logger.error(f"Error reconciling pending RTDB sync: {e}")
            try:
                db.session.rollback()
            except Exception:
                pass
            return 0, 0

def sync_all_driver_assignments_to_firebase(authorized_reconciliation=False):
    """
    Safely synchronizes driver assignments from SQLite to Firebase RTDB.
    Guards against running when active unconfirmed outbox operations exist.
    Performs per-driver conditional synchronization or multi-path PATCH after resolving pending outbox records.
    """
    with assignment_coordination_guard():
        try:
            pending_outbox = AssignmentOutbox.query.filter(AssignmentOutbox.status != 'RESOLVED').first()
            if pending_outbox:
                rec_count, rem_count = reconcile_pending_rtdb_assignments()
                if rem_count > 0 and not authorized_reconciliation:
                    return False, f"Safety guard triggered: {rem_count} unconfirmed outbox operations pending. Bulk sync deferred."

            drivers = User.query.filter_by(role='DRIVER').all()
            if not drivers:
                return False, "Safety guard triggered: SQLite driver table is empty. Bulk wipe aborted."

            id_token = get_firebase_token()
            if not id_token:
                return False, "No Firebase admin token available"
            firebase_url = get_firebase_rtdb_url()
            import requests

            success_count = 0
            failed_count = 0
            failed_details = []
            for d in drivers:
                target_truck = d.truck_id if d.truck_id is not None else None
                if target_truck is None and not authorized_reconciliation:
                    continue
                led = DriverLifecycleLedger.query.filter_by(generation_id=d.generation_id).first() if d.generation_id else None
                effective_rev = max(d.assignment_revision or 0, led.last_revision or 0 if led else 0)
                if d.assignment_revision != effective_rev:
                    d.assignment_revision = effective_rev
                    if led:
                        led.last_revision = effective_rev
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                s_ok, s_err = set_driver_rtdb_assignment(
                    driver_id=d.id,
                    truck_id=target_truck,
                    generation_id=d.generation_id,
                    revision=effective_rev,
                    retries=1
                )
                if s_ok:
                    success_count += 1
                else:
                    failed_count += 1
                    failed_details.append(f"Driver {d.id} (truck {target_truck}, rev {effective_rev}): {s_err}")
                    app.logger.warning(f"Bulk conditional sync for driver {d.id} failed: {s_err}")

            if failed_count == 0:
                msg = f"Synchronized {success_count} driver assignments conditionally"
                app.logger.info(msg)
                return True, msg
            else:
                msg = f"Bulk conditional sync partial: {success_count} succeeded, {failed_count} failed ({', '.join(failed_details)})"
                app.logger.warning(msg)
                return False, msg
        except Exception as e:
            app.logger.error(f"Bulk driver assignment synchronization error: {e}")
            return False, str(e)

# Automatic startup recovery hook for incomplete / interrupted operations
with app.app_context():
    try:
        reconcile_pending_rtdb_assignments()
    except Exception as _startup_rec_err:
        app.logger.warning(f"Startup pending RTDB reconciliation notice: {_startup_rec_err}")

@app.route('/api/firebase_custom_token', methods=['GET', 'POST'])
def api_firebase_custom_token():
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Driver-Token') or request.headers.get('X-Admin-Token') or request.args.get('token')

    user = None
    if token:
        user = verify_auth_token(token)
    else:
        user = get_authenticated_identity()

    if not user:
        return jsonify({'error': 'Unauthorized: Valid authentication token required'}), 401
    if not getattr(user, 'is_active', True):
        return jsonify({'error': 'Forbidden: Account is deactivated'}), 403

    try:
        role_upper = (getattr(user, 'role', '') or '').strip().upper()
        if role_upper == 'DRIVER':
            with assignment_coordination_guard():
                driver = db.session.get(User, user.id)
                if not driver or (driver.role or '').strip().upper() != 'DRIVER':
                    return jsonify({'error': 'Driver record not found'}), 404

                target_truck = driver.truck_id
                sync_ok, sync_err = set_driver_rtdb_assignment(driver.id, target_truck)
                if not sync_ok:
                    app.logger.warning(f"Driver RTDB assignment sync failure on token issuance for driver {driver.id}: {sync_err}")
                    err_msg = f'Unable to verify real-time revocation status: {sync_err}. Please retry.' if target_truck is None else f'Unable to verify real-time dispatch synchronization: {sync_err}. Please retry.'
                    return jsonify({
                        'error': err_msg,
                        'success': False
                    }), 503

                custom_token, claims = create_firebase_custom_token(driver)
                if not custom_token:
                    diag = get_firebase_admin_diagnostic()
                    return jsonify({
                        'error': 'Firebase Admin service unavailable',
                        'diagnostic': diag
                    }), 503

                return jsonify({
                    'success': True,
                    'firebase_custom_token': custom_token,
                    'uid': f"user_{driver.id}",
                    'claims': claims,
                    'project_id': 'wasteroutelive',
                    'expires_in': 3600
                })
        elif role_upper == 'ADMIN':
            custom_token, claims = create_firebase_custom_token(user)
            if not custom_token:
                diag = get_firebase_admin_diagnostic()
                return jsonify({
                    'error': 'Firebase Admin service unavailable',
                    'diagnostic': diag
                }), 503

            return jsonify({
                'success': True,
                'firebase_custom_token': custom_token,
                'uid': f"user_{user.id}",
                'claims': claims,
                'project_id': 'wasteroutelive',
                'expires_in': 3600
            })
        else:
            return jsonify({'error': 'Forbidden: Unauthorized role for Firebase access'}), 403
    except Exception as e:
        app.logger.error(f"Error generating Firebase custom token: {e}")
        return jsonify({'error': 'Failed to generate Firebase custom token'}), 500

PERMISSION_MODULES = [
    {
        'id': 'routes_generate',
        'name': 'Generate New Routes',
        'permissions': [
            {'key': 'routes.generate_view', 'name': 'View Route Generator', 'title': 'View Route Generator', 'desc': 'Access route generator interface and maps', 'description': 'Access route generator interface and maps', 'is_sensitive': False},
            {'key': 'routes.generate_create', 'name': 'Generate Routes', 'title': 'Generate Routes', 'desc': 'Run AI route optimization algorithms', 'description': 'Run AI route optimization algorithms', 'is_sensitive': False},
            {'key': 'routes.generate_upload', 'name': 'Upload Customer Files', 'title': 'Upload Customer Files', 'desc': 'Upload Excel or CSV files for optimization', 'description': 'Upload Excel or CSV files for optimization', 'is_sensitive': False},
            {'key': 'routes.generate_save_template', 'name': 'Save Route Templates', 'title': 'Save Route Templates', 'desc': 'Save generated routes as reusable templates', 'description': 'Save generated routes as reusable templates', 'is_sensitive': False}
        ]
    },
    {
        'id': 'routes_dashboard',
        'name': 'Route Dashboard',
        'permissions': [
            {'key': 'routes.view', 'name': 'View Routes', 'title': 'View Routes', 'desc': 'View route summaries and dashboard', 'description': 'View route summaries and dashboard', 'is_sensitive': False},
            {'key': 'routes.view_details', 'name': 'View Route Details', 'title': 'View Route Details', 'desc': 'Inspect stop sequences and customer profiles', 'description': 'Inspect stop sequences and customer profiles', 'is_sensitive': False},
            {'key': 'routes.edit', 'name': 'Edit Routes', 'title': 'Edit Routes', 'desc': 'Modify stops, reorder routes, rebalance clusters', 'description': 'Modify stops, reorder routes, rebalance clusters', 'is_sensitive': False},
            {'key': 'routes.assign_driver', 'name': 'Assign Drivers', 'title': 'Assign Drivers', 'desc': 'Assign routes to active drivers and trucks', 'description': 'Assign routes to active drivers and trucks', 'is_sensitive': False},
            {'key': 'routes.deploy', 'name': 'Deploy Routes', 'title': 'Deploy Routes', 'desc': 'Deploy routes to live fleet tracking', 'description': 'Deploy routes to live fleet tracking', 'is_sensitive': True},
            {'key': 'routes.delete', 'name': 'Delete Routes', 'title': 'Delete Routes', 'desc': 'Unassign and remove operational routes', 'description': 'Unassign and remove operational routes', 'is_sensitive': True}
        ]
    },
    {
        'id': 'live_tracking',
        'name': 'Live Tracking',
        'permissions': [
            {'key': 'tracking.view_map', 'name': 'View Live Map', 'title': 'View Live Map', 'desc': 'View live tracking map and real-time trucks', 'description': 'View live tracking map and real-time trucks', 'is_sensitive': False},
            {'key': 'tracking.view_trucks', 'name': 'View Truck Locations', 'title': 'View Truck Locations', 'desc': 'Monitor real-time GPS coordinates of fleet', 'description': 'Monitor real-time GPS coordinates of fleet', 'is_sensitive': False},
            {'key': 'tracking.view_driver_progress', 'name': 'View Driver Progress', 'title': 'View Driver Progress', 'desc': 'Track stop completion percentages and metrics', 'description': 'Track stop completion percentages and metrics', 'is_sensitive': False},
            {'key': 'tracking.view_details', 'name': 'Access Tracking Details', 'title': 'Access Tracking Details', 'desc': 'Inspect telemetry, timestamps, and status details', 'description': 'Inspect telemetry, timestamps, and status details', 'is_sensitive': False}
        ]
    },
    {
        'id': 'master_customers',
        'name': 'Master Customer List',
        'permissions': [
            {'key': 'customers.view', 'name': 'View Customers', 'title': 'View Customers', 'desc': 'Browse and search master customer directory', 'description': 'Browse and search master customer directory', 'is_sensitive': False},
            {'key': 'customers.create', 'name': 'Add Customers', 'title': 'Add Customers', 'desc': 'Register new customers into master database', 'description': 'Register new customers into master database', 'is_sensitive': False},
            {'key': 'customers.edit', 'name': 'Edit Customers', 'title': 'Edit Customers', 'desc': 'Modify customer names, addresses, and coordinates', 'description': 'Modify customer names, addresses, and coordinates', 'is_sensitive': False},
            {'key': 'customers.archive', 'name': 'Archive Customers', 'title': 'Archive Customers', 'desc': 'Archive or delete customers from master list', 'description': 'Archive or delete customers from master list', 'is_sensitive': True},
            {'key': 'customers.import_excel', 'name': 'Import Excel Files', 'title': 'Import Excel Files', 'desc': 'Bulk import customers from .xlsx and .xls files', 'description': 'Bulk import customers from .xlsx and .xls files', 'is_sensitive': False},
            {'key': 'customers.import_word', 'name': 'Import Word Files', 'title': 'Import Word Files', 'desc': 'Bulk import customers from .docx table files', 'description': 'Bulk import customers from .docx table files', 'is_sensitive': False},
            {'key': 'customers.import_csv', 'name': 'Import CSV Files', 'title': 'Import CSV Files', 'desc': 'Bulk import customers from .csv files', 'description': 'Bulk import customers from .csv files', 'is_sensitive': False},
            {'key': 'customers.export', 'name': 'Export Customers', 'title': 'Export Customers', 'desc': 'Download master customer database exports', 'description': 'Download master customer database exports', 'is_sensitive': False}
        ]
    },
    {
        'id': 'templates',
        'name': 'Saved Templates Library',
        'permissions': [
            {'key': 'templates.view', 'name': 'View Templates', 'title': 'View Templates', 'desc': 'Browse saved route templates library', 'description': 'Browse saved route templates library', 'is_sensitive': False},
            {'key': 'templates.create', 'name': 'Create Templates', 'title': 'Create Templates', 'desc': 'Create new route templates', 'description': 'Create new route templates', 'is_sensitive': False},
            {'key': 'templates.edit', 'name': 'Edit Templates', 'title': 'Edit Templates', 'desc': 'Modify existing saved templates', 'description': 'Modify existing saved templates', 'is_sensitive': False},
            {'key': 'templates.delete', 'name': 'Delete Templates', 'title': 'Delete Templates', 'desc': 'Permanently delete saved templates', 'description': 'Permanently delete saved templates', 'is_sensitive': True},
            {'key': 'templates.add_customer', 'name': 'Add Customers to Templates', 'title': 'Add Customers to Templates', 'desc': 'Directly append customers to saved templates', 'description': 'Directly append customers to saved templates', 'is_sensitive': False},
            {'key': 'templates.remove_customer', 'name': 'Remove Customers from Templates', 'title': 'Remove Customers from Templates', 'desc': 'Remove customer stops from saved templates', 'description': 'Remove customer stops from saved templates', 'is_sensitive': False},
            {'key': 'templates.deploy', 'name': 'Deploy Templates', 'title': 'Deploy Templates', 'desc': 'Deploy saved template to live fleet', 'description': 'Deploy saved template to live fleet', 'is_sensitive': True}
        ]
    },
    {
        'id': 'drivers',
        'name': 'Driver Management',
        'permissions': [
            {'key': 'drivers.view', 'name': 'View Drivers', 'title': 'View Drivers', 'desc': 'View driver roster and current assignments', 'description': 'View driver roster and current assignments', 'is_sensitive': False},
            {'key': 'drivers.create', 'name': 'Create Drivers', 'title': 'Create Drivers', 'desc': 'Create new driver login accounts', 'description': 'Create new driver login accounts', 'is_sensitive': False},
            {'key': 'drivers.edit', 'name': 'Edit Drivers', 'title': 'Edit Drivers', 'desc': 'Update driver names and credentials', 'description': 'Update driver names and credentials', 'is_sensitive': False},
            {'key': 'drivers.delete', 'name': 'Delete Drivers', 'title': 'Delete Drivers', 'desc': 'Permanently delete driver accounts', 'description': 'Permanently delete driver accounts', 'is_sensitive': True},
            {'key': 'drivers.assign_truck', 'name': 'Assign Trucks', 'title': 'Assign Trucks', 'desc': 'Change driver truck allocations and RTDB sync', 'description': 'Change driver truck allocations and RTDB sync', 'is_sensitive': False}
        ]
    },
    {
        'id': 'trucks',
        'name': 'Truck Management',
        'permissions': [
            {'key': 'trucks.view', 'name': 'View Trucks', 'title': 'View Trucks', 'desc': 'View fleet vehicles and operational status', 'description': 'View fleet vehicles and operational status', 'is_sensitive': False},
            {'key': 'trucks.create', 'name': 'Add Trucks', 'title': 'Add Trucks', 'desc': 'Register new trucks into the fleet', 'description': 'Register new trucks into the fleet', 'is_sensitive': False},
            {'key': 'trucks.edit', 'name': 'Edit Trucks', 'title': 'Edit Trucks', 'desc': 'Update truck capacities and descriptions', 'description': 'Update truck capacities and descriptions', 'is_sensitive': False},
            {'key': 'trucks.delete', 'name': 'Delete Trucks', 'title': 'Delete Trucks', 'desc': 'Remove trucks from active fleet', 'description': 'Remove trucks from active fleet', 'is_sensitive': True}
        ]
    },
    {
        'id': 'users',
        'name': 'User Management',
        'permissions': [
            {'key': 'users.view', 'name': 'View Admin Users', 'title': 'View Admin Users', 'desc': 'View admin user accounts, roles, and status', 'description': 'View admin user accounts, roles, and status', 'is_sensitive': True},
            {'key': 'users.create', 'name': 'Create Admin Users', 'title': 'Create Admin Users', 'desc': 'Create new admin accounts with initial permissions', 'description': 'Create new admin accounts with initial permissions', 'is_sensitive': True},
            {'key': 'users.edit', 'name': 'Edit Admin Users', 'title': 'Edit Admin Users', 'desc': 'Update admin names, emails, and credentials', 'description': 'Update admin names, emails, and credentials', 'is_sensitive': True},
            {'key': 'users.change_permissions', 'name': 'Change Permissions', 'title': 'Change Permissions', 'desc': 'Grant or revoke feature-level permissions', 'description': 'Grant or revoke feature-level permissions', 'is_sensitive': True},
            {'key': 'users.activate_deactivate', 'name': 'Activate / Deactivate Users', 'title': 'Activate / Deactivate Users', 'desc': 'Enable or disable admin accounts', 'description': 'Enable or disable admin accounts', 'is_sensitive': True},
            {'key': 'users.revoke', 'name': 'Revoke User Access', 'title': 'Revoke User Access', 'desc': 'Instantly invalidate all active user sessions', 'description': 'Instantly invalidate all active user sessions', 'is_sensitive': True}
        ]
    }
]

# Ensure bidirectional alias compatibility: title <-> name, description <-> desc
for _mod in PERMISSION_MODULES:
    for _p in _mod.get('permissions', []):
        _p['title'] = _p.get('title') or _p.get('name') or _p.get('key')
        _p['name'] = _p.get('name') or _p.get('title') or _p.get('key')
        _p['description'] = _p.get('description') or _p.get('desc') or ''
        _p['desc'] = _p.get('desc') or _p.get('description') or ''

ALL_PERMISSION_KEYS = {p['key'] for mod in PERMISSION_MODULES for p in mod['permissions']}

def validate_password_strength(pw):
    if not pw or len(pw) < 8:
        return False, "Password must be at least 8 characters long."
    import re
    if not re.search(r'[A-Za-z]', pw):
        return False, "Password must contain at least one letter."
    if not re.search(r'\d', pw):
        return False, "Password must contain at least one number."
    return True, ""

def log_admin_action(acting_user, action, target_user=None, details=None):
    try:
        acting_id = acting_user.id if acting_user else None
        acting_name = getattr(acting_user, 'username', 'system') if acting_user else 'system'
        target_id = target_user.id if target_user else None
        target_name = getattr(target_user, 'username', None) if target_user else None
        entry = AdminAuditLog(
            acting_admin_id=acting_id,
            acting_username=acting_name,
            target_user_id=target_id,
            target_username=target_name,
            action=action,
            details=details
        )
        db.session.add(entry)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        app.logger.warning(f"Error logging admin action: {e}")

def get_authenticated_identity():
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Admin-Token') or request.headers.get('X-Driver-Token')
    
    # Accept query parameter token only for designated mobile iframe page routes, strictly rejecting it on API endpoints and file downloads
    IFRAME_PAGE_ROUTES = {
        '/', '/admin', '/dashboard', '/routes', '/live_dashboard', '/live', '/driver',
        '/generate', '/select-start-point', '/select_start_point',
        '/master-customers', '/admin/customers', '/saved-templates', '/admin/templates'
    }
    if request.path in IFRAME_PAGE_ROUTES:
        token = token or request.args.get('admin_token') or request.args.get('token')
    
    if token:
        u = verify_auth_token(token)
        if u and getattr(u, 'is_active', True):
            try:
                if session.get('user_id') != u.id:
                    session['user_id'] = u.id
                    session['auth_version'] = getattr(u, 'auth_version', 1)
                    if 'csrf_token' not in session:
                        session['csrf_token'] = _secrets.token_hex(32)
            except Exception:
                pass
            return u
        return None
        
    user_id = session.get('user_id')
    if not user_id:
        return None
    try:
        user_id = int(user_id)
    except (ValueError, TypeError):
        session.pop('user_id', None)
        session.pop('auth_version', None)
        return None
        
    u = db.session.get(User, user_id)
    if not u or not getattr(u, 'is_active', True):
        session.pop('user_id', None)
        session.pop('auth_version', None)
        return None
        
    sess_auth_version = session.get('auth_version')
    if sess_auth_version is not None and getattr(u, 'auth_version', 1) != sess_auth_version:
        session.pop('user_id', None)
        session.pop('auth_version', None)
        return None
        
    return u

def get_current_user():
    return get_authenticated_identity()

def get_user_permissions(user):
    if not user or user.role != 'ADMIN' or not getattr(user, 'is_active', True):
        return set()
    if getattr(user, 'is_superadmin', False) or user.username == 'admin':
        return set(ALL_PERMISSION_KEYS)
    perms = UserPermission.query.filter_by(user_id=user.id).all()
    return {p.permission for p in perms}

def user_has_permission(user, permission_key):
    if not user or user.role != 'ADMIN' or not getattr(user, 'is_active', True):
        return False
    if getattr(user, 'is_superadmin', False) or user.username == 'admin':
        return True
    from flask import g
    if not hasattr(g, '_cached_user_perms') or getattr(g, '_cached_user_id', None) != user.id:
        g._cached_user_perms = get_user_permissions(user)
        g._cached_user_id = user.id
    return permission_key in g._cached_user_perms

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        u = get_authenticated_identity()
        if not u:
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
            return redirect(url_for('login', next=request.path))
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        u = get_authenticated_identity()
        if not u:
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'error': 'Unauthorized: Login required'}), 401
            return redirect(url_for('login', next=request.path))
        if u.role != 'ADMIN':
            return jsonify({'error': 'Forbidden: Admin access required'}), 403
        return f(*args, **kwargs)
    return decorated_function

def permission_required(permission_key):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = get_current_user()
            if not user:
                if request.is_json or request.path.startswith('/api/'):
                    return jsonify({'error': 'Unauthorized: Login required'}), 401
                return redirect(url_for('login', next=request.path))
            if user.role != 'ADMIN':
                return jsonify({'error': 'Forbidden: Admin access required'}), 403
            if not user_has_permission(user, permission_key):
                if request.is_json or request.path.startswith('/api/'):
                    try:
                        log_admin_action(
                            acting_user=user,
                            action='UNAUTHORIZED_ATTEMPT',
                            details=f"Denied permission '{permission_key}' on endpoint '{request.path}'"
                        )
                    except Exception:
                        pass
                    return jsonify({'error': f"Forbidden: You do not have permission '{permission_key}' to perform this action"}), 403
                flash("Access denied: You do not have permission to access this feature.", "error")
                return render_template('admin_dashboard.html', initial_tab='overview', access_error=f"Forbidden: You do not have permission '{permission_key}' to access this feature"), 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator

def any_permission_required(*permission_keys):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            user = get_current_user()
            if not user:
                if request.is_json or request.path.startswith('/api/'):
                    return jsonify({'error': 'Unauthorized: Login required'}), 401
                return redirect(url_for('login', next=request.path))
            if user.role != 'ADMIN':
                return jsonify({'error': 'Forbidden: Admin access required'}), 403
            has_any = any(user_has_permission(user, pk) for pk in permission_keys)
            if not has_any:
                if request.is_json or request.path.startswith('/api/'):
                    try:
                        log_admin_action(
                            acting_user=user,
                            action='UNAUTHORIZED_ATTEMPT',
                            details=f"Denied permissions '{permission_keys}' on endpoint '{request.path}'"
                        )
                    except Exception:
                        pass
                    return jsonify({'error': 'Forbidden: Insufficient permissions to perform this action'}), 403
                flash("Access denied: You do not have permission to access this feature.", "error")
                return render_template('admin_dashboard.html', initial_tab='overview', access_error="Forbidden: Insufficient permissions to access this feature"), 403
            return f(*args, **kwargs)
        return decorated_function
    return decorator

leg_cache = {}

def _is_actionable_pending_stop(c):
    """Return True only if Customer stop c is an active, actionable pending stop."""
    if c is None:
        return False
    if (c.id is not None and c.id <= -1000) or (c.name or '').strip() == 'End Location / Depot':
        return False
    if (getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE').strip().upper() in ('INACTIVE', 'ARCHIVED'):
        return False
    st = (getattr(c, 'status', 'PENDING') or 'PENDING').strip().upper()
    if st in ('COMPLETED', 'DONE', 'COMPLETE', 'SKIPPED', 'SKIP', 'CANCELLED', 'CANCELED'):
        return False
    conf = (getattr(c, 'confirmation', 'NOT_CONFIRMED') or 'NOT_CONFIRMED').strip().upper()
    if conf in ('CANCELLED', 'CANCELED') and not bool(getattr(c, 'deliver_bag', False)):
        return False
    return st == 'PENDING'


def _get_active_assigned_driver_details(exclude_template_id=None):
    """Return list of dicts for active drivers who genuinely have >= 1 actionable pending stop."""
    q = User.query.filter(
        User.role == 'DRIVER',
        User.is_active == True,
        User.assigned_template_id != None,
        User.truck_id != None
    )
    if exclude_template_id is not None:
        try:
            q = q.filter(User.assigned_template_id != int(exclude_template_id))
        except Exception:
            pass
    details = []
    for d in q.all():
        truck_stops = Customer.query.filter(
            Customer.truck_id == d.truck_id,
            Customer.id > -1000
        ).all()
        pending_cnt = sum(1 for c in truck_stops if _is_actionable_pending_stop(c))
        if pending_cnt > 0:
            details.append({
                'driver_id': d.id,
                'driver_name': d.name or d.username,
                'truck_id': int(d.truck_id),
                'assigned_template_id': d.assigned_template_id,
                'pending_stops': pending_cnt,
            })
    return details


def get_active_assigned_trucks(exclude_template_id=None):
    return {d['truck_id'] for d in _get_active_assigned_driver_details(exclude_template_id=exclude_template_id)}

def allocate_customer_id(raw_id, is_depot, truck_id, existing_ids, max_id_tracker):
    """
    Safely allocates a unique ID for a Customer stop without colliding with
    existing database IDs or earlier stops in the same batch.
    - Depots get special negative IDs: -1000 - truck_id.
    - Regular stops preserve their positive raw_id if available, but if raw_id
      is already taken or non-positive, increments max_id_tracker until an unused
      positive ID is found.
    - Always advances max_id_tracker so subsequent collisions never reuse the ID.
    """
    if is_depot or raw_id <= -1000:
        cid = -1000 - int(truck_id or 1)
        if cid in existing_ids:
            Customer.query.filter_by(id=cid).delete()
            existing_ids.discard(cid)
        existing_ids.add(cid)
        return cid
    else:
        cid = raw_id
        while cid in existing_ids or cid <= 0:
            max_id_tracker[0] += 1
            cid = max_id_tracker[0]
        if cid > max_id_tracker[0]:
            max_id_tracker[0] = cid
        existing_ids.add(cid)
        return cid

def _route_metrics_cache_load():
    try:
        row = Metadata.query.filter_by(key='route_metrics_cache').first()
        if row and row.value:
            data = json.loads(row.value)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _route_metrics_cache_save(cache_dict):
    try:
        if len(cache_dict) > 50:
            sorted_items = sorted(
                cache_dict.items(),
                key=lambda kv: (kv[1].get('computed_at', 0) if isinstance(kv[1], dict) else 0),
                reverse=True
            )[:50]
            cache_dict = dict(sorted_items)
        row = Metadata.query.filter_by(key='route_metrics_cache').first()
        if not row:
            row = Metadata(key='route_metrics_cache')
            db.session.add(row)
        row.value = json.dumps(cache_dict)
    except Exception as cache_err:
        app.logger.warning(f"[ROUTE METRICS] Cache save skipped: {cache_err}")


def _parse_metric_coord(coord_str):
    """Parse 'lat, lng' into (lat, lng) if valid, else None."""
    if not coord_str:
        return None
    try:
        parts = [p.strip() for p in str(coord_str).split(',')]
        if len(parts) < 2:
            return None
        ok, la, ln = _is_valid_coord_pair(parts[0], parts[1])
        return (la, ln) if ok else None
    except Exception:
        return None


def _compute_chunk_google_directions(chunk, gmaps_key, route_key=None):
    """Calculate road distance (m) and driving duration (s) for ordered chunk using Google Maps Directions API."""
    if not gmaps_key or len(chunk) < 2:
        return False, 0.0, 0.0, 'missing_key'
    params = {
        'origin': f"{chunk[0][0]},{chunk[0][1]}",
        'destination': f"{chunk[-1][0]},{chunk[-1][1]}",
        'mode': 'driving',
        'key': gmaps_key
    }
    if len(chunk) > 2:
        params['waypoints'] = "|".join(f"{p[0]},{p[1]}" for p in chunk[1:-1])
    try:
        resp = requests.get("https://maps.googleapis.com/maps/api/directions/json", params=params, timeout=8)
        if resp.status_code != 200:
            app.logger.warning(f"[ROUTE METRICS] provider=google_maps route={route_key} status=HTTP_{resp.status_code} reason=non_200")
            return False, 0.0, 0.0, f"HTTP_{resp.status_code}"
        data = resp.json()
        g_status = data.get('status')
        routes = data.get('routes') or []
        if g_status != 'OK' or not routes:
            reason = data.get('error_message') or g_status or 'empty_routes'
            app.logger.warning(f"[ROUTE METRICS] provider=google_maps route={route_key} status={g_status} reason={reason}")
            return False, 0.0, 0.0, str(reason)
        legs = routes[0].get('legs') or []
        if len(legs) != len(chunk) - 1:
            app.logger.warning(f"[ROUTE METRICS] provider=google_maps route={route_key} status=LEG_MISMATCH expected={len(chunk)-1} got={len(legs)}")
            return False, 0.0, 0.0, 'leg_count_mismatch'

        total_d = 0.0
        total_t = 0.0
        for idx, leg in enumerate(legs):
            dist_val = (leg.get('distance') or {}).get('value')
            dur_obj = leg.get('duration_in_traffic') or leg.get('duration') or {}
            dur_val = dur_obj.get('value')
            if dist_val is None or dur_val is None:
                return False, 0.0, 0.0, 'missing_leg_values'
            d_f = float(dist_val)
            t_f = float(dur_val)
            c1, c2 = chunk[idx], chunk[idx + 1]
            key = ((round(c1[0], 5), round(c1[1], 5)), (round(c2[0], 5), round(c2[1], 5)))
            leg_cache[key] = (t_f, d_f)
            total_d += d_f
            total_t += t_f
        return True, total_t, total_d, None
    except Exception as exc:
        app.logger.warning(f"[ROUTE METRICS] provider=google_maps route={route_key} status=EXCEPTION reason={type(exc).__name__}")
        return False, 0.0, 0.0, type(exc).__name__


def _compute_chunk_osrm(chunk, route_key=None):
    """Calculate road distance (m) and driving duration (s) for ordered chunk using OSRM Driving API."""
    if len(chunk) < 2:
        return False, 0.0, 0.0, 'insufficient_waypoints'
    coords_str = ";".join(f"{lon},{lat}" for lat, lon in chunk)
    osrm_url = f"https://router.project-osrm.org/route/v1/driving/{coords_str}?overview=false"
    try:
        resp = requests.get(osrm_url, headers={'User-Agent': 'TrashTrekyx-Optimizer/2.0'}, timeout=6)
        if resp.status_code != 200:
            app.logger.warning(f"[ROUTE METRICS] provider=osrm route={route_key} status=HTTP_{resp.status_code} reason=non_200")
            return False, 0.0, 0.0, f"HTTP_{resp.status_code}"
        data = resp.json()
        code = data.get('code')
        routes = data.get('routes') or []
        if code != 'Ok' or not routes:
            reason = data.get('message') or code or 'empty_routes'
            app.logger.warning(f"[ROUTE METRICS] provider=osrm route={route_key} status={code} reason={reason}")
            return False, 0.0, 0.0, str(reason)
        legs = routes[0].get('legs') or []
        if len(legs) != len(chunk) - 1:
            app.logger.warning(f"[ROUTE METRICS] provider=osrm route={route_key} status=LEG_MISMATCH expected={len(chunk)-1} got={len(legs)}")
            return False, 0.0, 0.0, 'leg_count_mismatch'

        total_d = 0.0
        total_t = 0.0
        for idx, leg in enumerate(legs):
            d_raw = leg.get('distance')
            t_raw = leg.get('duration')
            if d_raw is None or t_raw is None:
                return False, 0.0, 0.0, 'missing_leg_values'
            d_f = float(d_raw)
            t_f = float(t_raw)
            if not (d_f >= 0 and t_f >= 0):
                return False, 0.0, 0.0, 'negative_leg_values'
            c1, c2 = chunk[idx], chunk[idx + 1]
            key = ((round(c1[0], 5), round(c1[1], 5)), (round(c2[0], 5), round(c2[1], 5)))
            leg_cache[key] = (t_f, d_f)
            total_d += d_f
            total_t += t_f
        return True, total_t, total_d, None
    except Exception as exc:
        app.logger.warning(f"[ROUTE METRICS] provider=osrm route={route_key} status=EXCEPTION reason={type(exc).__name__}")
        return False, 0.0, 0.0, type(exc).__name__


def _compute_metrics_for_stops_detailed(stops, start_coord_str, end_coord_str=None, route_key=None, force_refresh=False):
    """
    Compute reliable ordered route distance (meters) and duration (seconds: drive + 300s/stop service)
    with priority: Google Maps Directions -> OSRM Driving -> Geodesic fallback.
    Persists route-sequence cached results in Metadata['route_metrics_cache'].
    """
    import hashlib
    from geopy.distance import geodesic

    if not stops:
        return {
            'status': 'OK',
            'distance_m': 0,
            'duration_s': 0,
            'drive_duration_s': 0,
            'service_duration_s': 0,
            'provider': 'none',
            'error': None,
            'stop_count': 0,
            'valid_stop_count': 0,
            'cached': False,
            'sig': None
        }

    depots = [
        s for s in stops
        if (s.id <= -1000 or s.name == 'End Location / Depot') and _is_valid_coord_pair(s.lat, s.lng)[0]
    ]
    non_cancelled_real = [
        s for s in stops
        if s.id > -1000 and s.name != 'End Location / Depot'
        and not (s.confirmation == 'CANCELLED' and not getattr(s, 'deliver_bag', False))
    ]
    real_stops = []
    for s in non_cancelled_real:
        ok, la, ln = _is_valid_coord_pair(s.lat, s.lng)
        if ok:
            real_stops.append((s, la, ln))

    if len(non_cancelled_real) == 0:
        return {
            'status': 'OK',
            'distance_m': 0,
            'duration_s': 0,
            'drive_duration_s': 0,
            'service_duration_s': 0,
            'provider': 'none',
            'error': None,
            'stop_count': 0,
            'valid_stop_count': 0,
            'cached': False,
            'sig': None
        }

    if len(real_stops) == 0:
        app.logger.warning(f"[ROUTE METRICS] route={route_key} status=UNAVAILABLE reason=missing_valid_stop_coordinates stops={len(non_cancelled_real)}")
        return {
            'status': 'UNAVAILABLE',
            'distance_m': None,
            'duration_s': None,
            'drive_duration_s': None,
            'service_duration_s': 0,
            'provider': 'none',
            'error': 'Missing or invalid coordinates on all customer stops.',
            'stop_count': len(non_cancelled_real),
            'valid_stop_count': 0,
            'cached': False,
            'sig': None
        }

    start_pt = _parse_metric_coord(start_coord_str)
    depot_stop = depots[-1] if depots else None
    end_pt = None
    if depot_stop is not None:
        _, ela, eln = _is_valid_coord_pair(depot_stop.lat, depot_stop.lng)
        end_pt = (ela, eln)
    elif end_coord_str:
        end_pt = _parse_metric_coord(end_coord_str)

    waypoints = []
    if start_pt is not None:
        waypoints.append(start_pt)
    for _, la, ln in real_stops:
        waypoints.append((la, ln))
    if end_pt is not None:
        waypoints.append(end_pt)

    if len(waypoints) < 2:
        app.logger.warning(f"[ROUTE METRICS] route={route_key} status=UNAVAILABLE reason=insufficient_waypoints valid_stops={len(real_stops)}")
        return {
            'status': 'UNAVAILABLE',
            'distance_m': None,
            'duration_s': None,
            'drive_duration_s': None,
            'service_duration_s': 300 * len(real_stops),
            'provider': 'none',
            'error': 'Insufficient valid coordinates to calculate route distance and time.',
            'stop_count': len(non_cancelled_real),
            'valid_stop_count': len(real_stops),
            'cached': False,
            'sig': None
        }

    gmaps_key = os.environ.get('GMAPS_API_KEY')
    provider_mode = 'gmaps' if gmaps_key else 'osrm'
    sig_str = f"v2:{provider_mode}:s{len(real_stops)}:" + "|".join(f"{pt[0]:.5f},{pt[1]:.5f}" for pt in waypoints)
    sig = hashlib.md5(sig_str.encode('utf-8')).hexdigest()

    cache_dict = _route_metrics_cache_load()
    if not force_refresh and sig in cache_dict:
        cached = cache_dict[sig]
        if isinstance(cached, dict) and cached.get('status') == 'OK':
            c_prov = cached.get('provider', 'none')
            age_s = time.time() - float(cached.get('computed_at', 0) or 0)
            # Reuse geodesic fallback for up to 5 min; reuse road providers indefinitely until sequence changes
            if c_prov in ('google_maps', 'osrm', 'mixed') or age_s < 300:
                res = dict(cached)
                res['cached'] = True
                res['sig'] = sig
                return res

    total_dist_m = 0.0
    total_drive_s = 0.0
    service_duration_s = 300 * len(real_stops)
    providers_used = set()
    failure_reasons = []

    chunk_size = 25
    for i in range(0, len(waypoints) - 1, chunk_size - 1):
        chunk = waypoints[i:i + chunk_size]
        if len(chunk) < 2:
            break
        chunk_ok = False

        if gmaps_key:
            ok_g, ch_t, ch_d, g_err = _compute_chunk_google_directions(chunk, gmaps_key, route_key=route_key)
            if ok_g:
                total_dist_m += ch_d
                total_drive_s += ch_t
                providers_used.add('google_maps')
                chunk_ok = True
            elif g_err:
                failure_reasons.append(f"gmaps:{g_err}")

        if not chunk_ok:
            ok_o, ch_t, ch_d, o_err = _compute_chunk_osrm(chunk, route_key=route_key)
            if ok_o:
                total_dist_m += ch_d
                total_drive_s += ch_t
                providers_used.add('osrm')
                chunk_ok = True
            elif o_err:
                failure_reasons.append(f"osrm:{o_err}")

        if not chunk_ok:
            for j in range(len(chunk) - 1):
                c1, c2 = chunk[j], chunk[j + 1]
                key = ((round(c1[0], 5), round(c1[1], 5)), (round(c2[0], 5), round(c2[1], 5)))
                if key not in leg_cache:
                    dist_m = float(geodesic(c1, c2).meters)
                    leg_cache[key] = (dist_m / 10.0, dist_m)
                t, d = leg_cache[key]
                total_dist_m += float(d)
                total_drive_s += float(t)
            providers_used.add('geodesic')

    if len(providers_used) == 1:
        provider_label = next(iter(providers_used))
    elif len(providers_used) > 1:
        provider_label = 'mixed'
    else:
        provider_label = 'none'

    dist_int = int(round(total_dist_m))
    drive_int = int(round(total_drive_s))
    total_int = drive_int + service_duration_s
    now_ts = int(time.time())
    err_note = '; '.join(dict.fromkeys(failure_reasons)) if failure_reasons and provider_label == 'geodesic' else None

    result = {
        'status': 'OK',
        'distance_m': dist_int,
        'duration_s': total_int,
        'drive_duration_s': drive_int,
        'service_duration_s': service_duration_s,
        'provider': provider_label,
        'error': err_note,
        'stop_count': len(non_cancelled_real),
        'valid_stop_count': len(real_stops),
        'cached': False,
        'sig': sig,
        'computed_at': now_ts
    }
    cache_dict[sig] = dict(result)
    _route_metrics_cache_save(cache_dict)

    app.logger.info(
        f"[ROUTE METRICS] route={route_key} provider={provider_label} dist_m={dist_int} "
        f"drive_s={drive_int} service_s={service_duration_s} total_s={total_int} "
        f"stops={len(real_stops)}/{len(non_cancelled_real)} status=OK"
        + (f" fallback_reason={err_note}" if err_note else "")
    )
    return result


def _compute_metrics_for_stops(stops, start_coord_str, end_coord_str=None):
    detailed = _compute_metrics_for_stops_detailed(stops, start_coord_str, end_coord_str=end_coord_str)
    if detailed.get('status') != 'OK' or detailed.get('distance_m') is None or detailed.get('duration_s') is None:
        return 0, 0
    return int(detailed['duration_s']), int(detailed['distance_m'])


def recompute_route_metrics(force_refresh=False):
    import json
    try:
        start_meta = Metadata.query.filter_by(key='start_coords').first()
        start_coords = json.loads(start_meta.value) if (start_meta and start_meta.value) else ['23.0225, 72.5714']
        if not start_coords:
            start_coords = ['23.0225, 72.5714']

        end_meta = Metadata.query.filter_by(key='end_coords').first()
        end_coords = json.loads(end_meta.value) if (end_meta and end_meta.value) else []

        ws_meta = Metadata.query.filter_by(key='workspace_truck_ids').first()
        ws_trucks = None
        if ws_meta and ws_meta.value:
            try:
                ws_trucks = json.loads(ws_meta.value)
            except Exception:
                ws_trucks = None

        route_times = []
        route_distances = []
        assigned_metrics_map = {}

        # 1. Compute metrics for ALL assigned trucks, keyed by truck_id
        assigned_customers = Customer.query.filter(Customer.truck_id != None).order_by(Customer.truck_id, Customer.stop_number).all()
        truck_map = {}
        for c in assigned_customers:
            truck_map.setdefault(int(c.truck_id), []).append(c)

        for idx, truck_id in enumerate(sorted(truck_map.keys())):
            s_coord = start_coords[min(idx, len(start_coords) - 1)]
            e_coord = end_coords[min(idx, len(end_coords) - 1)] if end_coords else None
            det = _compute_metrics_for_stops_detailed(
                truck_map[truck_id], s_coord, end_coord_str=e_coord,
                route_key=f"truck_{truck_id}", force_refresh=force_refresh
            )
            assigned_metrics_map[str(truck_id)] = det

        if ws_trucks and len(ws_trucks) > 0:
            ws_tids = [int(t) for t in ws_trucks if t is not None and int(t) in truck_map]
            target_tids = sorted(ws_tids) if ws_tids else sorted(truck_map.keys())
        else:
            target_tids = sorted(truck_map.keys())

        for tid in target_tids:
            det = assigned_metrics_map.get(str(tid), {})
            route_times.append(int(det.get('duration_s') or 0) if det.get('status') == 'OK' else 0)
            route_distances.append(int(det.get('distance_m') or 0) if det.get('status') == 'OK' else 0)

        # 2. Unassigned deployed routes
        unassigned_stops = Customer.query.filter(Customer.truck_id.is_(None)).order_by(Customer.stop_number.asc()).all()
        if unassigned_stops:
            unassigned_map = {}
            for c in unassigned_stops:
                rk = c.deployed_route_key or 'unassigned_default'
                unassigned_map.setdefault(rk, []).append(c)
            ua_meta_row = Metadata.query.filter_by(key='unassigned_routes').first()
            ua_list = json.loads(ua_meta_row.value) if (ua_meta_row and ua_meta_row.value) else []
            ua_by_key = {u.get('route_key'): u for u in ua_list if isinstance(u, dict) and u.get('route_key')}
            for rk, stops in unassigned_map.items():
                ua_entry = ua_by_key.get(rk)
                if ua_entry is None:
                    ua_entry = {'route_key': rk, 'start_coord': start_coords[0], 'end_coord': end_coords[0] if end_coords else None}
                    ua_list.append(ua_entry)
                    ua_by_key[rk] = ua_entry
                s_coord = ua_entry.get('start_coord') or start_coords[0]
                e_coord = ua_entry.get('end_coord') or (end_coords[0] if end_coords else None)
                det = _compute_metrics_for_stops_detailed(
                    stops, s_coord, end_coord_str=e_coord, route_key=rk, force_refresh=force_refresh
                )
                ua_entry['duration_s'] = det.get('duration_s')
                ua_entry['distance_m'] = det.get('distance_m')
                ua_entry['drive_duration_s'] = det.get('drive_duration_s')
                ua_entry['service_duration_s'] = det.get('service_duration_s')
                ua_entry['metrics_provider'] = det.get('provider')
                ua_entry['metrics_status'] = det.get('status')
                ua_entry['metrics_error'] = det.get('error')
            if not ua_meta_row:
                ua_meta_row = Metadata(key='unassigned_routes')
                db.session.add(ua_meta_row)
            ua_meta_row.value = json.dumps(ua_list)

        for k_meta, v_meta in [
            ('assigned_route_metrics', json.dumps(assigned_metrics_map)),
            ('route_times', json.dumps(route_times)),
            ('route_distances', json.dumps(route_distances))
        ]:
            m_row = Metadata.query.filter_by(key=k_meta).first()
            if not m_row:
                m_row = Metadata(key=k_meta)
                db.session.add(m_row)
            m_row.value = v_meta

        db.session.commit()
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        app.logger.error(f"Error recomputing route metrics: {e}")

@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        raw_identity = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
        
        allowed, rate_err = check_login_rate_limit(ip, identity=raw_identity)
        if not allowed:
            return render_template('login.html', error=rate_err), 429

        from werkzeug.security import check_password_hash
        user = User.query.filter(
            (db.func.lower(User.username) == raw_identity.lower()) | 
            (db.func.lower(User.email) == raw_identity.lower())
        ).first()
        if user and check_password_hash(user.password_hash, password):
            if not getattr(user, 'is_active', True):
                error = 'Your account has been deactivated. Please contact the administrator.'
                if request.is_json:
                    return jsonify({'error': error}), 403
                return render_template('login.html', error=error)
            clear_login_attempts(ip, identity=raw_identity)
            import datetime as _dt
            user.last_login = _dt.datetime.now(_dt.timezone.utc)
            db.session.commit()
            session.clear()
            session['user_id'] = user.id
            session['auth_version'] = getattr(user, 'auth_version', 1)
            session['csrf_token'] = _secrets.token_hex(32)
            
            next_url = request.args.get('next') or request.form.get('next')
            if not next_url or not next_url.startswith('/') or next_url.startswith('//') or '\\' in next_url:
                if user.role == 'DRIVER':
                    next_url = url_for('driver_view')
                else:
                    next_url = url_for('dashboard')
            return redirect(next_url)
        else:
            record_login_attempt(ip, raw_identity, is_failed=True)
            error = 'Invalid username or password.'
            if request.is_json:
                return jsonify({'error': error}), 401
            return render_template('login.html', error=error)
    return render_template('login.html', error=error)

@app.route('/logout')
def logout():
    session.clear()
    resp = make_response(redirect(url_for('login')))
    resp.delete_cookie(app.config.get('SESSION_COOKIE_NAME', 'session'))
    resp.delete_cookie('XSRF-TOKEN')
    resp.headers['Clear-Site-Data'] = '"cache", "cookies", "storage"'
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp

@app.route('/privacy-policy')
def privacy_policy():
    return render_template('privacy_policy.html')

@app.route('/generate')
@app.route('/select-start-point')
@permission_required('routes.generate_view')
def index():
    return render_template('select_start_point.html')

@app.route('/')
@app.route('/dashboard')
@app.route('/admin')
@admin_required
def dashboard():
    caller = get_current_user()
    initial_tab = request.args.get('tab', 'overview')
    if initial_tab in ['customers', 'master-customers']:
        if not (getattr(caller, 'is_superadmin', False) or user_has_permission(caller, 'customers.view')):
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'error': "Forbidden: You do not have permission 'customers.view'"}), 403
            return render_template('admin_dashboard.html', initial_tab='overview', access_error="Forbidden: Access to Master Customers denied"), 403
        try:
            migrate_saved_template_customers_to_master()
        except Exception:
            pass
    elif initial_tab == 'templates':
        if not (getattr(caller, 'is_superadmin', False) or user_has_permission(caller, 'templates.view')):
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'error': "Forbidden: You do not have permission 'templates.view'"}), 403
            return render_template('admin_dashboard.html', initial_tab='overview', access_error="Forbidden: Access to Saved Templates denied"), 403
    elif initial_tab == 'drivers':
        if not (getattr(caller, 'is_superadmin', False) or user_has_permission(caller, 'drivers.view')):
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'error': "Forbidden: You do not have permission 'drivers.view'"}), 403
            return render_template('admin_dashboard.html', initial_tab='overview', access_error="Forbidden: Access to Driver Management denied"), 403
    elif initial_tab == 'users':
        if not (getattr(caller, 'is_superadmin', False) or user_has_permission(caller, 'users.view')):
            if request.is_json or request.path.startswith('/api/'):
                return jsonify({'error': "Forbidden: You do not have permission 'users.view'"}), 403
            return render_template('admin_dashboard.html', initial_tab='overview', access_error="Forbidden: Access to User Management denied"), 403
    return render_template('admin_dashboard.html', initial_tab=initial_tab)

@app.route('/master-customers')
@app.route('/admin/customers')
@permission_required('customers.view')
def admin_customers_page():
    try:
        migrate_saved_template_customers_to_master()
    except Exception:
        pass
    return render_template('admin_dashboard.html', initial_tab='customers')

@app.route('/saved-templates')
@app.route('/admin/templates')
@permission_required('templates.view')
def admin_templates_page():
    return render_template('admin_dashboard.html', initial_tab='templates')

@app.route('/routes')
@permission_required('routes.view')
def route_dashboard():
    return render_template('live_dashboard.html')

@app.route('/live')
@permission_required('tracking.view_map')
def live_tracking():
    resp = make_response(render_template('live_tracking.html'))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp

def ensure_driver_truck_assignments():
    """
    Inspect active driver-to-truck assignments and report any duplicate truck_id holders.
    CRITICAL INVARIANTS:
    - Deliberately unassigned/benched drivers (truck_id is None) remain untouched.
    - Existing driver records are NEVER arbitrarily overwritten or deleted to resolve conflicts.
    - Returns list of unresolved conflicts for explicit Admin resolution.
    """
    with assignment_coordination_guard():
        conflicts = detect_truck_assignment_conflicts()
        if conflicts:
            app.logger.warning(
                "ensure_driver_truck_assignments detected conflicting truck assignments awaiting manual Admin resolution: %s",
                conflicts
            )
        return conflicts

@app.route('/api/drivers', methods=['GET'])
@any_permission_required('drivers.view', 'trucks.view')
def get_drivers():
    drivers = User.query.filter_by(role='DRIVER').order_by(User.truck_id.asc(), User.id.asc()).all()
    trucks_list, available_trucks, conflicts = _get_fleet_trucks_payload()
    conflicting_tids = {c['truck_id'] for c in conflicts}
    drivers_data = []
    for d in drivers:
        assigned_name = "No Route Assigned"
        if getattr(d, 'assigned_template_id', None):
            t = db.session.get(SavedTemplate, d.assigned_template_id)
            if t:
                assigned_name = t.name
        is_act = bool(getattr(d, 'is_active', True))
        drivers_data.append({
            'id': d.id,
            'username': d.username,
            'name': d.name,
            'truck_id': d.truck_id,
            'is_active': is_act,
            'has_conflict': bool(is_act and d.truck_id is not None and int(d.truck_id) in conflicting_tids),
            'password_hash': 'redacted',
            'assigned_template_id': getattr(d, 'assigned_template_id', None),
            'assigned_template_name': assigned_name
        })
    return jsonify({
        'drivers': drivers_data,
        'trucks': trucks_list,
        'available_trucks': available_trucks,
        'conflicts': conflicts
    })

@app.route('/api/trucks', methods=['GET', 'POST'])
def manage_trucks():
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True) or caller.role != 'ADMIN':
        return jsonify({'error': 'Unauthorized: Administrator privileges required'}), 401

    if request.method == 'GET':
        if not (user_has_permission(caller, 'trucks.view') or
                user_has_permission(caller, 'drivers.view') or
                user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: Insufficient permissions'}), 403
        trucks_list, available_trucks, conflicts = _get_fleet_trucks_payload()
        return jsonify({
            'success': True,
            'trucks': trucks_list,
            'available_trucks': available_trucks,
            'conflicts': conflicts
        })

    if not user_has_permission(caller, 'trucks.create'):
        return jsonify({'error': "Forbidden: You do not have permission 'trucks.create'"}), 403

    data = request.get_json(silent=True) or {}
    raw_tid = data.get('truck_id') if 'truck_id' in data else data.get('id')
    custom_name = (data.get('name') or '').strip()

    with assignment_coordination_guard():
        if raw_tid is not None and str(raw_tid).strip() != '':
            try:
                tid = int(str(raw_tid).strip())
                if tid <= 0:
                    return jsonify({'error': 'Truck ID must be a positive integer'}), 400
            except (ValueError, TypeError):
                return jsonify({'error': 'Invalid truck ID'}), 400
            existing = db.session.get(Truck, tid)
            if existing and existing.is_active:
                return jsonify({'error': f'Truck {tid} already exists in fleet'}), 409
        else:
            used = {t.id for t in Truck.query.filter_by(is_active=True).all()}
            used.update(
                int(u.truck_id) for u in User.query.filter(
                    User.role == 'DRIVER', User.is_active == True, User.truck_id.isnot(None)
                ).all()
            )
            tid = 1
            while tid in used:
                tid += 1

        trk = db.session.get(Truck, tid)
        if trk:
            trk.is_active = True
            trk.name = custom_name or trk.name or f"Truck {tid}"
        else:
            trk = Truck(id=tid, name=custom_name or f"Truck {tid}", is_active=True)
            db.session.add(trk)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': f'Failed to register truck: {e}'}), 500

        trucks_list, available_trucks, conflicts = _get_fleet_trucks_payload()
        return jsonify({
            'success': True,
            'truck': {'id': trk.id, 'name': trk.name},
            'trucks': trucks_list,
            'available_trucks': available_trucks,
            'conflicts': conflicts
        }), 201

@app.route('/api/trucks/<int:truck_id>', methods=['DELETE'])
@permission_required('trucks.delete')
def delete_truck(truck_id):
    with assignment_coordination_guard():
        trk = db.session.get(Truck, int(truck_id))
        if not trk or not trk.is_active:
            return jsonify({'error': f'Truck {truck_id} not found'}), 404
        holders = _find_conflicting_active_drivers(truck_id)
        if holders:
            return _truck_conflict_error_response(
                truck_id,
                holders,
                prefix=f"Cannot delete Truck {truck_id} while assigned to {', '.join(h.name or h.username for h in holders)}. Release it first."
            )
        db.session.delete(trk)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': f'Failed to delete truck: {e}'}), 500
        trucks_list, available_trucks, conflicts = _get_fleet_trucks_payload()
        return jsonify({
            'success': True,
            'trucks': trucks_list,
            'available_trucks': available_trucks,
            'conflicts': conflicts
        })

@app.route('/api/admin/resolve_truck_conflicts', methods=['POST'])
@any_permission_required('drivers.assign_truck', 'drivers.edit', 'system.database_repair')
def resolve_truck_conflicts():
    """Explicit Admin conflict resolution: retain selected driver (or release all) without deleting accounts."""
    caller = get_authenticated_identity()
    data = request.get_json(silent=True) or {}
    try:
        tid = int(data.get('truck_id'))
        if tid <= 0:
            raise ValueError()
    except Exception:
        return jsonify({'error': 'Valid positive truck_id is required'}), 400

    raw_keep_id = data.get('keep_driver_id')
    keep_driver_id = None
    if raw_keep_id is not None and str(raw_keep_id).strip() != '':
        try:
            keep_driver_id = int(raw_keep_id)
        except Exception:
            return jsonify({'error': 'Invalid keep_driver_id'}), 400

    with assignment_coordination_guard():
        holders = _find_conflicting_active_drivers(tid)
        if len(holders) <= 1:
            idx_ok, remaining = _ensure_driver_truck_unique_index()
            return jsonify({
                'success': True,
                'message': f'Truck {tid} has no duplicate driver assignments.',
                'unique_index_enforced': idx_ok,
                'conflicts': remaining
            })

        holder_ids = {h.id for h in holders}
        if keep_driver_id is not None and keep_driver_id not in holder_ids:
            return jsonify({'error': 'keep_driver_id must be one of the drivers currently sharing this truck'}), 400

        released = [h for h in holders if keep_driver_id is None or h.id != keep_driver_id]
        rev_map = {}
        for r in released:
            if not r.generation_id:
                r.generation_id = uuid.uuid4().hex
            rev_map[r.id] = allocate_next_assignment_revision()
            rev_ok, rev_err = set_driver_rtdb_assignment(r.id, None)
            if not rev_ok:
                return jsonify({'error': f'Failed to revoke live tracking for {r.name or r.username}: {rev_err}'}), 502

        try:
            _ensure_truck_record(tid, commit=False)
            for r in released:
                r.truck_id = None
                r.assigned_template_id = None
                r.assignment_revision = rev_map[r.id]
                led = DriverLifecycleLedger.query.filter_by(generation_id=r.generation_id).first()
                if led:
                    led.last_revision = max(led.last_revision or 0, rev_map[r.id])
                else:
                    db.session.add(DriverLifecycleLedger(
                        generation_id=r.generation_id, driver_id=r.id, is_active=True, last_revision=rev_map[r.id]
                    ))
                upsert_driver_live_state(r.id, truck_id=None, status='offline', clear_coords=True, commit=False)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': f'Database error resolving truck conflict: {e}'}), 500

        _clear_firebase_truck_stale_gps(tid, clear_driver_meta=(keep_driver_id is None))
        if keep_driver_id is not None:
            keeper = db.session.get(User, keep_driver_id)
            if keeper and not (app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False)):
                try:
                    id_token = get_firebase_token()
                    if id_token:
                        requests.patch(
                            f"{get_firebase_rtdb_url()}/trucks/{tid}.json?{get_firebase_auth_param(id_token)}",
                            json={"driverName": keeper.name or keeper.username, "driverId": keeper.id},
                            timeout=4
                        )
                except Exception:
                    pass

        idx_ok, remaining = _ensure_driver_truck_unique_index()
        try:
            log_admin_action(
                acting_user=caller,
                action='RESOLVE_TRUCK_CONFLICT',
                target_user=(db.session.get(User, keep_driver_id) if keep_driver_id else None),
                details=f"Resolved Truck {tid} conflict: kept={keep_driver_id}, released={[r.id for r in released]}"
            )
        except Exception:
            pass
        trucks_list, available_trucks, conflicts = _get_fleet_trucks_payload()
        return jsonify({
            'success': True,
            'unique_index_enforced': idx_ok,
            'trucks': trucks_list,
            'available_trucks': available_trucks,
            'conflicts': conflicts
        })

@app.route('/upload', methods=['POST'])
@permission_required('routes.generate_upload')
def upload():
    if 'file' not in request.files: return "No file part", 400
    file = request.files['file']
    if file.filename == '': return "No selected file", 400

    ext = os.path.splitext(file.filename)[1].lower()
    ALLOWED_EXTENSIONS = {'.xlsx', '.xls', '.csv', '.docx'}
    if ext not in ALLOWED_EXTENSIONS:
        return jsonify({'error': f"File format '{ext}' is not supported. Allowed formats: {', '.join(sorted(ALLOWED_EXTENSIONS))}"}), 400

    # Content signature & magic bytes validation (anti-spoofing)
    header_bytes = file.read(16)
    file.seek(0)
    if ext in ('.xlsx', '.docx') and not header_bytes.startswith(b'PK\x03\x04'):
        return jsonify({'error': 'Malformed or spoofed file: missing valid zip container header.'}), 400
    if ext == '.xls' and not header_bytes.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'):
        return jsonify({'error': 'Malformed or spoofed file: missing valid compound binary header.'}), 400
    if ext == '.csv' and b'\x00' in header_bytes:
        return jsonify({'error': 'Malformed or spoofed CSV file: binary content detected.'}), 400
        
    start_coords_json = request.form.get('start_coords_json')
    end_coords_json = request.form.get('end_coords_json')
    
    try:
        num_trucks = int(request.form.get('num_trucks') or 3)
    except ValueError:
        num_trucks = 3
    
    if not start_coords_json or not end_coords_json: return "Missing coordinates", 400
    
    import json
    try:
        starts_str = json.loads(start_coords_json)
        ends_str = json.loads(end_coords_json)
        if not isinstance(starts_str, list) or not isinstance(ends_str, list):
            return jsonify({'error': 'Coordinates must be JSON lists of "lat,lng" strings'}), 400
        start_coords = [ (float(x.split(',')[0].strip()), float(x.split(',')[1].strip())) for x in starts_str ]
        end_coords = [ (float(x.split(',')[0].strip()), float(x.split(',')[1].strip())) for x in ends_str ]
    except (ValueError, TypeError, IndexError, json.JSONDecodeError, AttributeError) as coord_err:
        return jsonify({'error': f'Malformed start or end coordinates: {coord_err}'}), 400
    
    import uuid
    safe_filename = f"upload_{uuid.uuid4().hex}{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], safe_filename)
    file.save(filepath)
    
    try:
        customers_data = read_data_file(filepath)
    except Exception as read_err:
        app.logger.error(f"Error parsing uploaded file: {read_err}")
        return jsonify({'error': f"Failed to parse customer file: {str(read_err)}"}), 400
    finally:
        try:
            if os.path.exists(filepath):
                os.remove(filepath)
        except Exception:
            pass

    if not customers_data: return "No valid customer data found", 400
        
    valid_customers_data = [c for c in customers_data if c.get('lat') is not None and c.get('lng') is not None and c.get('geocode_quality') != 'FAILED']
    aco = ACO_VRP(start_coords, end_coords, valid_customers_data, num_trucks=num_trucks)
    routes, route_times, route_distances = aco.run()
    
    # Filter out empty routes so truck numbering is always sequential (e.g. 1, 2, 3)
    # If the AI determines a truck isn't needed, it will drop the last truck instead of the first one.
    active_routes = []
    active_route_times = []
    active_route_distances = []
    for r, t, d in zip(routes, route_times, route_distances):
        if len(r) > 0:
            active_routes.append(r)
            active_route_times.append(t)
            active_route_distances.append(d)
            
    import secrets
    driver_tokens = {}
    protected_trucks = get_active_assigned_trucks()
    used_trucks = set(protected_trucks)
    workspace_trucks = []
    
    for truck_idx, route in enumerate(active_routes):
        truck_id = truck_idx + 1
        while truck_id in used_trucks:
            truck_id += 1
        used_trucks.add(truck_id)
        workspace_trucks.append(truck_id)
        driver_tokens[str(truck_id)] = secrets.token_urlsafe(16)
        
        for stop_num, customer_id in enumerate(route):
            for c in customers_data:
                if c['id'] == customer_id:
                    c['truck'] = truck_id
                    c['stop_number'] = stop_num + 1
                    
        # Append End Location as the final stop
        if end_coords:
            end_idx = min(truck_idx, len(end_coords) - 1)
            depot_lat, depot_lng = end_coords[end_idx]
            customers_data.append({
                'id': -1000 - truck_id,
                'name': 'End Location / Depot',
                'phone': '',
                'address': 'Return to Depot',
                'location_url': '',
                'lat': depot_lat,
                'lng': depot_lng,
                'status': 'PENDING',
                'truck': truck_id,
                'stop_number': len(route) + 1
            })

    # Validation checks
    assigned_ids = set()
    duplicate_ids = set()
    for route in active_routes:
        for cid in route:
            if cid in assigned_ids:
                duplicate_ids.add(cid)
            assigned_ids.add(cid)
    
    unassigned_customers = [c['id'] for c in customers_data if 'stop_number' not in c and c['id'] > -1000]
    if duplicate_ids:
        print(f"[WARNING] Route generation assigned duplicate stops: {duplicate_ids}")
    if unassigned_customers:
        print(f"[WARNING] Route generation failed to assign stops for: {unassigned_customers}")

    # Clear old unassigned/non-active data while preserving active assigned trucks
    if protected_trucks:
        Customer.query.filter((Customer.truck_id == None) | (~Customer.truck_id.in_(list(protected_trucks)))).delete(synchronize_session=False)
    else:
        Customer.query.delete()
    # Preserve system and operational metadata keys
    PROTECTED_METADATA_KEYS = {'pending_rtdb_sync', 'initial_templates_seeded', 'migration_in_progress'}
    Metadata.query.filter(Metadata.key.notin_(PROTECTED_METADATA_KEYS)).delete(synchronize_session=False)
    
    # Insert new data
    import json
    m1 = Metadata(key='start_coords', value=json.dumps(starts_str))
    m2 = Metadata(key='end_coords', value=json.dumps(ends_str))
    m3 = Metadata(key='route_times', value=json.dumps(active_route_times))
    m4 = Metadata(key='route_distances', value=json.dumps(active_route_distances))
    m_tokens = Metadata(key='driver_tokens', value=json.dumps(driver_tokens))
    m_template = Metadata(key='is_from_template', value='false')
    m_ws = Metadata(key='workspace_truck_ids', value=json.dumps(workspace_trucks))
    outliers = [{
        'id': c['id'], 'name': c['name'], 'address': c.get('address', ''),
        'lat': c['lat'], 'lng': c['lng'], 'distance_km': c.get('outlier_distance_km', 0),
        'warning': c.get('outlier_warning', '')
    } for c in customers_data if c.get('is_outlier')]
    m_outliers = Metadata(key='outlier_warnings', value=json.dumps(outliers))
    db.session.add_all([m1, m2, m3, m4, m_tokens, m_template, m_ws, m_outliers])
    
    db.session.flush()
    existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
    max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
    if max_id < 0:
        max_id = 0
    max_id_tracker = [max_id]

    for c in customers_data:
        raw_id = int(c['id'])
        truck_val = int(c.get('truck') or 1)
        is_depot = (raw_id <= -1000 or c.get('name') == 'End Location / Depot')
        cid = allocate_customer_id(raw_id, is_depot, truck_val, existing_ids, max_id_tracker)
        c['id'] = cid
        new_cust = Customer(
            id=cid, name=c['name'], phone=c.get('phone') or '', address=c.get('address') or '',
            location_url=c.get('location_url') or '', lat=c.get('lat'), lng=c.get('lng'),
            status=c.get('status', 'PENDING'), truck_id=truck_val, stop_number=c.get('stop_number'),
            confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
            deliver_bag=bool(c.get('deliver_bag', False)),
            customer_status=c.get('customer_status', 'ACTIVE'),
            geocode_quality=c.get('geocode_quality', 'UNKNOWN'),
            coord_source=c.get('coord_source', 'UNKNOWN'),
            is_manually_corrected=c.get('is_manually_corrected', False)
        )
        db.session.add(new_cust)

    for _wt in workspace_trucks:
        if _wt and int(_wt) > 0:
            _ensure_truck_record(int(_wt), commit=False)
    db.session.commit()

    # INSERT TO FIREBASE
    try:
        import requests
        firebase_url = get_firebase_rtdb_url()
        
        id_token = get_firebase_token()
        if id_token:
            
            # Clear only non-protected old data in Firebase
            trucks_res = requests.get(f"{firebase_url}/trucks.json?{get_firebase_auth_param(id_token)}")
            if trucks_res.status_code == 200 and trucks_res.json():
                trucks_data = trucks_res.json()
                trucks_items = trucks_data.items() if isinstance(trucks_data, dict) else enumerate(trucks_data) if isinstance(trucks_data, list) else []
                for tid, val in trucks_items:
                    if val is not None:
                        try:
                            if int(tid) in protected_trucks:
                                continue
                        except:
                            pass
                        requests.delete(f"{firebase_url}/trucks/{tid}.json?{get_firebase_auth_param(id_token)}")
                    
            routes_res = requests.get(f"{firebase_url}/routes.json?{get_firebase_auth_param(id_token)}")
            if routes_res.status_code == 200 and routes_res.json():
                routes_data = routes_res.json()
                routes_items = routes_data.items() if isinstance(routes_data, dict) else enumerate(routes_data) if isinstance(routes_data, list) else []
                for rid, val in routes_items:
                    if val is not None:
                        try:
                            tid_num = int(str(rid).replace('route_', ''))
                            if tid_num in protected_trucks:
                                continue
                        except:
                            pass
                        requests.delete(f"{firebase_url}/routes/{rid}.json?{get_firebase_auth_param(id_token)}")
            
            # Group updates by route
            routes_payload = {}
            for c in customers_data:
                tid = c.get('truck')
                if tid:
                    route_key = f"route_{tid}"
                    if route_key not in routes_payload: routes_payload[route_key] = {}
                    
                    routes_payload[route_key][str(c['id'])] = {
                        "name": c['name'],
                        "address": c['address'],
                        "phone": c.get('phone', ''),
                        "lat": c['lat'],
                        "lng": c['lng'],
                        "sequence": c.get('stop_number', None),
                        "status": "PENDING",
                        "confirmation": c.get("confirmation", "NOT_CONFIRMED"),
                        "deliver_bag": bool(c.get("deliver_bag", False)),
                        "customer_status": c.get("customer_status", "ACTIVE")
                    }
                    
            for route_key, stops in routes_payload.items():
                res = requests.put(f"{firebase_url}/routes/{route_key}.json?{get_firebase_auth_param(id_token)}", json={"stops": stops})
                if res.status_code != 200:
                    print(f"Failed to write {route_key}: {res.text}")
                    
                # also init the truck so it exists for tracking
                tid = route_key.split('_')[1]
                requests.put(f"{firebase_url}/trucks/{tid}.json?{get_firebase_auth_param(id_token)}", json={"status": "offline"})
        else:
            print("Backend Firebase Auth failed:", auth_res.text)
            
    except Exception as e:
        print("Firebase sync error:", e)


    return redirect(url_for('route_dashboard'))

@app.route('/api/driver_login', methods=['POST'])
@app.route('/api/app_login', methods=['POST'])
def driver_login():
    data = request.get_json(silent=True) or {}
    raw_username = (data.get('username') or '').strip()
    raw_password = data.get('password') or ''
    
    if not raw_username or not raw_password:
        return jsonify({'error': 'Please enter both username and password'}), 400
    
    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
    allowed, rate_err = check_login_rate_limit(ip, identity=raw_username)
    if not allowed:
        return jsonify({'error': rate_err}), 429
    
    from werkzeug.security import check_password_hash
    user = User.query.filter(db.func.lower(User.username) == raw_username.lower()).first()
    if not user and '@' in raw_username:
        user = User.query.filter(
            User.email.isnot(None),
            User.email != '',
            db.func.lower(User.email) == raw_username.lower()
        ).first()
    if not user:
        user = User.query.filter_by(username=raw_username).first()
        
    if not user:
        record_login_attempt(ip, raw_username, is_failed=True)
        return jsonify({'error': 'Invalid username or password'}), 401
    
    pw_ok = check_password_hash(user.password_hash, raw_password) or check_password_hash(user.password_hash, raw_password.strip())
    if not pw_ok:
        record_login_attempt(ip, raw_username, is_failed=True)
        return jsonify({'error': 'Invalid username or password'}), 401
    
    if not getattr(user, 'is_active', True):
        return jsonify({'error': 'Account has been deactivated. Please contact administrator.'}), 403

    clear_login_attempts(ip, identity=raw_username)
    try:
        import datetime as _dt
        user.last_login = _dt.datetime.now(_dt.timezone.utc)
        db.session.commit()
    except Exception:
        db.session.rollback()

    auth_token = generate_auth_token(user)
    fb_custom_token = None
    try:
        if user.role == 'DRIVER':
            _sync_driver_assignment_best_effort(user)
        fb_custom_token, _ = create_firebase_custom_token(user)
    except Exception as fb_err:
        app.logger.warning(f"Could not generate Firebase custom token for login: {fb_err}")

    if user.role == 'ADMIN':
        session.clear()
        session['user_id'] = user.id
        session['auth_version'] = getattr(user, 'auth_version', 1)
        session['csrf_token'] = _secrets.token_hex(32)
        return jsonify({
            'success': True,
            'role': 'ADMIN',
            'token': auth_token,
            'firebase_custom_token': fb_custom_token,
            'user_id': user.id,
            'name': user.name or 'Admin',
            'username': user.username,
            'redirect_url': '/dashboard',
            'auth_url': f"/api/admin_token_auth?token={auth_token}&next=/dashboard"
        })
    elif user.role == 'DRIVER':
        stop_count = 0
        has_assigned_route = False
        if user.truck_id is not None:
            stop_count = Customer.query.filter(Customer.truck_id == user.truck_id, Customer.id > -1000).count()
            has_assigned_route = bool(user.assigned_template_id and stop_count > 0)
        return jsonify({
            'success': True,
            'role': 'DRIVER',
            'token': auth_token,
            'firebase_custom_token': fb_custom_token,
            'user_id': user.id,
            'name': user.name,
            'username': user.username,
            'truck_id': str(user.truck_id) if user.truck_id is not None else None,
            'has_assigned_route': has_assigned_route,
            'stop_count': stop_count
        })
    else:
        return jsonify({'error': f"Role '{user.role}' not permitted in mobile app"}), 403

@app.route('/api/admin_check')
@login_required
def admin_check():
    u = db.session.get(User, session.get('user_id'))
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Unauthorized'}), 403
    admins = User.query.filter_by(role='ADMIN').all()
    return jsonify({
        'admin_count': len(admins),
        'admin_usernames': [u.username for u in admins]
    })

@app.route('/api/admin_reset_password', methods=['POST'])
def admin_reset_password():
    data = request.get_json(silent=True) or {}
    secret_key = data.get('secret')
    new_password = data.get('new_password')
    username = (data.get('username') or 'admin').strip()

    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
    allowed, rate_err = check_login_rate_limit(ip, identity=f"reset:{username}")
    if not allowed:
        return jsonify({'error': rate_err}), 429

    configured_secret = os.environ.get('ADMIN_RESET_SECRET')
    if not configured_secret or not secret_key or not _hmac.compare_digest(str(secret_key), str(configured_secret)):
        record_login_attempt(ip, f"reset:{username}", is_failed=True)
        return jsonify({'error': 'Unauthorized'}), 403
    if not new_password:
        return jsonify({'error': 'New password required'}), 400
    clear_login_attempts(ip, identity=f"reset:{username}")

    from werkzeug.security import generate_password_hash
    user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if not user:
        user = User(username=username, password_hash=generate_password_hash(new_password), role='ADMIN', name='Admin')
        db.session.add(user)
    else:
        user.password_hash = generate_password_hash(new_password)
        user.role = 'ADMIN'
        user.auth_version = (user.auth_version or 1) + 1
    db.session.commit()
    return jsonify({'success': True, 'username': user.username, 'message': 'Admin password updated successfully'})

@app.route('/api/admin/handoff', methods=['POST'])
@admin_required
def api_admin_handoff():
    """Exchange a verified admin auth header/session for a short-lived (90s), single-use iframe handoff code."""
    admin_user = get_current_user()
    if not admin_user or admin_user.role != 'ADMIN' or not getattr(admin_user, 'is_active', True):
        return jsonify({'error': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    next_url = str(data.get('next') or '/dashboard').strip()
    if not next_url or not next_url.startswith('/') or next_url.startswith('//') or '\\' in next_url:
        next_url = '/dashboard'
    from urllib.parse import quote as _url_quote
    handoff_code = generate_handoff_code(admin_user)
    return jsonify({
        'success': True,
        'code': handoff_code,
        'expires_in': 90,
        'handoff_url': f"/api/admin_token_auth?code={_url_quote(handoff_code, safe='')}&next={_url_quote(next_url, safe='/')}"
    })

@app.route('/api/admin_token_auth')
def admin_token_auth():
    handoff_code = request.args.get('code')
    token = request.args.get('token') or request.args.get('admin_token')
    next_url = request.args.get('next', '/dashboard')
    if not next_url or not next_url.startswith('/') or next_url.startswith('//') or '\\' in next_url:
        next_url = '/dashboard'
    admin_user = None
    if handoff_code:
        admin_user = verify_handoff_code(handoff_code, max_age=90, consume=True)
    elif token:
        admin_user = verify_auth_token(token)
    if admin_user and admin_user.role == 'ADMIN' and getattr(admin_user, 'is_active', True):
        session.clear()
        session['user_id'] = admin_user.id
        session['auth_version'] = getattr(admin_user, 'auth_version', 1)
        session['csrf_token'] = _secrets.token_hex(32)
        return redirect(next_url)
    return redirect(url_for('login', reason='session_expired'))

@app.route('/api/app_user_info')
def app_user_info():
    user = None
    admin_token = request.args.get('admin_token') or request.headers.get('X-Admin-Token')
    if admin_token:
        admin_user = verify_auth_token(admin_token)
        if admin_user and admin_user.role == 'ADMIN' and getattr(admin_user, 'is_active', True):
            user = admin_user
    else:
        ident = get_authenticated_identity()
        if ident and getattr(ident, 'is_active', True):
            user = ident
    if user:
            fb_custom_token = None
            try:
                fb_custom_token, _ = create_firebase_custom_token(user)
            except Exception:
                pass
            return jsonify({
                'authenticated': True,
                'id': user.id,
                'username': user.username,
                'role': user.role,
                'name': user.name,
                'truck_id': user.truck_id,
                'firebase_custom_token': fb_custom_token
            })
    return jsonify({'authenticated': False}), 401

# -------------------------------------------------------------
# USER MANAGEMENT & GRANULAR PERMISSIONS API ENDPOINTS
# -------------------------------------------------------------

@app.route('/api/csrf_token', methods=['GET'])
@login_required
def api_csrf_token():
    return jsonify({
        'success': True,
        'csrf_token': get_csrf_token()
    })

@app.route('/api/auth/me', methods=['GET'])
@admin_required
def api_auth_me():
    user = get_current_user()
    if not user:
        return jsonify({'error': 'Unauthorized'}), 401
    perms = list(sorted(get_user_permissions(user)))
    return jsonify({
        'success': True,
        'user': {
            'id': user.id,
            'username': user.username,
            'name': user.name or user.username,
            'email': user.email or '',
            'is_superadmin': bool(getattr(user, 'is_superadmin', False)),
            'permissions': perms
        },
        'csrf_token': get_csrf_token()
    })

@app.route('/api/admin/permissions_meta', methods=['GET'])
@any_permission_required('users.view', 'users.create', 'users.change_permissions')
def api_admin_permissions_meta():
    return jsonify({
        'success': True,
        'modules': PERMISSION_MODULES,
        'all_keys': list(sorted(ALL_PERMISSION_KEYS))
    })

@app.route('/api/admin/users', methods=['GET'])
@permission_required('users.view')
def api_admin_get_users():
    users = User.query.filter_by(role='ADMIN').order_by(User.id.asc()).all()
    user_list = []
    for u in users:
        perms = list(sorted(get_user_permissions(u)))
        user_list.append({
            'id': u.id,
            'name': u.name or u.username,
            'username': u.username,
            'email': u.email or '',
            'is_active': bool(getattr(u, 'is_active', True)),
            'is_superadmin': bool(getattr(u, 'is_superadmin', False)),
            'auth_version': getattr(u, 'auth_version', 1),
            'last_login': u.last_login.strftime('%Y-%m-%d %H:%M') if u.last_login else None,
            'created_at': u.created_at.strftime('%Y-%m-%d %H:%M') if getattr(u, 'created_at', None) else None,
            'permissions': perms,
            'permission_count': len(perms)
        })
    return jsonify({'success': True, 'users': user_list})

@app.route('/api/admin/users', methods=['POST'])
@permission_required('users.create')
def api_admin_create_user():
    acting_user = get_current_user()
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    username = (data.get('username') or '').strip()
    email = (data.get('email') or '').strip()
    password = data.get('password') or ''
    confirm_password = data.get('confirm_password') or password
    is_active = bool(data.get('is_active', True))
    is_superadmin = bool(data.get('is_superadmin', False))
    requested_perms = data.get('permissions') or []

    # Validations
    if not name:
        return jsonify({'error': 'Full name is required'}), 400
    if not username or len(username) < 3:
        return jsonify({'error': 'Username must be at least 3 characters long'}), 400
    if not re.match(r'^[a-zA-Z0-9_.-]+$', username):
        return jsonify({'error': 'Username can only contain letters, numbers, underscores, dashes, and dots'}), 400
    if not email or '@' not in email:
        return jsonify({'error': 'A valid email address is required'}), 400
    if password != confirm_password:
        return jsonify({'error': 'Passwords do not match'}), 400

    pw_ok, pw_msg = validate_password_strength(password)
    if not pw_ok:
        return jsonify({'error': pw_msg}), 400

    # Uniqueness checks
    existing_user = User.query.filter(db.func.lower(User.username) == username.lower()).first()
    if existing_user:
        return jsonify({'error': f"Username '{username}' is already taken"}), 409

    existing_email = User.query.filter(db.func.lower(User.email) == email.lower()).first()
    if existing_email:
        return jsonify({'error': f"Email '{email}' is already associated with an account"}), 409

    # Authorization safeguards
    is_acting_super = getattr(acting_user, 'is_superadmin', False) or (acting_user and acting_user.username == 'admin')
    if is_superadmin and not is_acting_super:
        return jsonify({'error': 'Only super administrators can create super administrator accounts'}), 403

    if not is_acting_super:
        acting_perms = get_user_permissions(acting_user)
        disallowed = set(requested_perms) - acting_perms
        if disallowed:
            return jsonify({'error': f"You cannot grant permissions that you do not possess: {', '.join(sorted(disallowed))}"}), 403

    from werkzeug.security import generate_password_hash
    new_user = User(
        username=username,
        name=name,
        email=email,
        password_hash=generate_password_hash(password),
        role='ADMIN',
        is_active=is_active,
        is_superadmin=is_superadmin,
        auth_version=1
    )
    db.session.add(new_user)
    db.session.flush()

    if not is_superadmin:
        for pk in requested_perms:
            if pk in ALL_PERMISSION_KEYS:
                db.session.add(UserPermission(user_id=new_user.id, permission=pk))

    log_admin_action(
        acting_user=acting_user,
        action='USER_CREATED',
        target_user=new_user,
        details=f"Created admin user '{username}' (superadmin={is_superadmin}, active={is_active}, permissions={len(requested_perms)})"
    )
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f"Admin user '{username}' created successfully",
        'user': {
            'id': new_user.id,
            'name': new_user.name,
            'username': new_user.username,
            'email': new_user.email,
            'is_active': new_user.is_active,
            'is_superadmin': new_user.is_superadmin,
            'permissions': list(sorted(get_user_permissions(new_user)))
        }
    }), 201

@app.route('/api/admin/users/<int:user_id>', methods=['GET'])
@permission_required('users.view')
def api_admin_get_user(user_id):
    u = db.session.get(User, user_id)
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Admin user not found'}), 404
    perms = list(sorted(get_user_permissions(u)))
    return jsonify({
        'success': True,
        'user': {
            'id': u.id,
            'name': u.name or u.username,
            'username': u.username,
            'email': u.email or '',
            'is_active': bool(getattr(u, 'is_active', True)),
            'is_superadmin': bool(getattr(u, 'is_superadmin', False)),
            'auth_version': getattr(u, 'auth_version', 1),
            'last_login': u.last_login.strftime('%Y-%m-%d %H:%M') if u.last_login else None,
            'created_at': u.created_at.strftime('%Y-%m-%d %H:%M') if getattr(u, 'created_at', None) else None,
            'permissions': perms
        }
    })

@app.route('/api/admin/users/<int:user_id>', methods=['PUT'])
@permission_required('users.edit')
def api_admin_edit_user(user_id):
    acting_user = get_current_user()
    u = db.session.get(User, user_id)
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Admin user not found'}), 404

    is_acting_super = getattr(acting_user, 'is_superadmin', False) or (acting_user and acting_user.username == 'admin')
    if getattr(u, 'is_superadmin', False) and not is_acting_super:
        return jsonify({'error': 'Only super administrators can edit super administrator accounts'}), 403

    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    email = (data.get('email') or '').strip()
    new_password = data.get('password')

    if name:
        u.name = name

    if email and email.lower() != (u.email or '').lower():
        if '@' not in email:
            return jsonify({'error': 'A valid email address is required'}), 400
        conflict = User.query.filter(db.func.lower(User.email) == email.lower(), User.id != u.id).first()
        if conflict:
            return jsonify({'error': f"Email '{email}' is already associated with another account"}), 409
        u.email = email

    if new_password:
        pw_ok, pw_msg = validate_password_strength(new_password)
        if not pw_ok:
            return jsonify({'error': pw_msg}), 400
        from werkzeug.security import generate_password_hash
        u.password_hash = generate_password_hash(new_password)
        u.auth_version = (u.auth_version or 1) + 1
        log_admin_action(acting_user=acting_user, action='PASSWORD_RESET', target_user=u, details="Admin reset user password")

    log_admin_action(acting_user=acting_user, action='USER_UPDATED', target_user=u, details="Admin updated user profile")
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f"User '{u.username}' updated successfully",
        'user': {
            'id': u.id,
            'name': u.name,
            'username': u.username,
            'email': u.email,
            'is_active': u.is_active,
            'is_superadmin': u.is_superadmin
        }
    })

@app.route('/api/admin/users/<int:user_id>/permissions', methods=['PUT'])
@permission_required('users.change_permissions')
def api_admin_update_user_permissions(user_id):
    acting_user = get_current_user()
    u = db.session.get(User, user_id)
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Admin user not found'}), 404

    # Safeguard 1: User cannot edit their own permissions
    if u.id == acting_user.id:
        return jsonify({'error': 'You cannot modify your own permissions'}), 403

    # Safeguard 2: Primary administrator permissions are immutable
    if u.username == 'admin':
        return jsonify({'error': 'Permissions for the primary administrator cannot be modified'}), 403

    is_acting_super = getattr(acting_user, 'is_superadmin', False) or (acting_user and acting_user.username == 'admin')
    if getattr(u, 'is_superadmin', False) and not is_acting_super:
        return jsonify({'error': 'Only super administrators can modify permissions of super administrator accounts'}), 403

    data = request.get_json(silent=True) or {}
    requested_perms = data.get('permissions') or []

    # Safeguard 3: Ordinary admin cannot grant permissions they do not possess
    if not is_acting_super:
        acting_perms = get_user_permissions(acting_user)
        disallowed = set(requested_perms) - acting_perms
        if disallowed:
            return jsonify({'error': f"You cannot grant permissions that you do not possess: {', '.join(sorted(disallowed))}"}), 403

    # Apply permissions: clear existing and re-insert
    UserPermission.query.filter_by(user_id=u.id).delete()
    for pk in requested_perms:
        if pk in ALL_PERMISSION_KEYS:
            db.session.add(UserPermission(user_id=u.id, permission=pk))

    # Invalidate cached session authorization
    u.auth_version = (u.auth_version or 1) + 1

    log_admin_action(
        acting_user=acting_user,
        action='PERMISSIONS_UPDATED',
        target_user=u,
        details=f"Updated permissions for '{u.username}' to {len(requested_perms)} permissions"
    )
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f"Permissions updated successfully for '{u.username}'",
        'permissions': list(sorted(get_user_permissions(u)))
    })

@app.route('/api/admin/users/<int:user_id>/status', methods=['PUT'])
@permission_required('users.activate_deactivate')
def api_admin_update_user_status(user_id):
    acting_user = get_current_user()
    u = db.session.get(User, user_id)
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Admin user not found'}), 404

    data = request.get_json(silent=True) or {}
    if 'is_active' not in data:
        return jsonify({'error': 'Missing is_active boolean field'}), 400
    is_active = bool(data.get('is_active'))

    # Safeguard 1: User cannot deactivate themselves
    if u.id == acting_user.id and not is_active:
        return jsonify({'error': 'You cannot deactivate your own account'}), 403

    # Safeguard 2: Primary administrator cannot be deactivated
    if u.username == 'admin' and not is_active:
        return jsonify({'error': 'The primary administrator cannot be deactivated'}), 403

    # Safeguard 3: Last active super administrator protection
    if not is_active and getattr(u, 'is_superadmin', False):
        active_superadmins = User.query.filter_by(role='ADMIN', is_superadmin=True, is_active=True).count()
        if active_superadmins <= 1:
            return jsonify({'error': 'Cannot deactivate the last active super administrator'}), 400

    is_acting_super = getattr(acting_user, 'is_superadmin', False) or (acting_user and acting_user.username == 'admin')
    if getattr(u, 'is_superadmin', False) and not is_acting_super:
        return jsonify({'error': 'Only super administrators can alter super administrator status'}), 403

    u.is_active = is_active
    u.auth_version = (u.auth_version or 1) + 1  # Invalidate active sessions immediately upon deactivation

    action_name = 'USER_ACTIVATED' if is_active else 'USER_DEACTIVATED'
    log_admin_action(acting_user=acting_user, action=action_name, target_user=u, details=f"Set is_active={is_active}")
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f"User '{u.username}' has been {'activated' if is_active else 'deactivated'} successfully",
        'is_active': is_active
    })

@app.route('/api/admin/users/<int:user_id>/revoke', methods=['POST'])
@permission_required('users.revoke')
def api_admin_revoke_user_access(user_id):
    acting_user = get_current_user()
    u = db.session.get(User, user_id)
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Admin user not found'}), 404

    u.auth_version = (u.auth_version or 1) + 1
    log_admin_action(acting_user=acting_user, action='ACCESS_REVOKED', target_user=u, details=f"Revoked all active sessions for '{u.username}'")
    db.session.commit()

    return jsonify({
        'success': True,
        'message': f"All active sessions for user '{u.username}' have been revoked immediately."
    })

@app.route('/api/admin/users/<int:user_id>', methods=['DELETE'])
@admin_required
def api_admin_delete_user(user_id):
    acting_user = get_current_user()
    if not acting_user:
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401

    # Requirement 4.1: Only Super Admin can permanently delete users (derived strictly from trusted is_superadmin attribute)
    is_acting_super = bool(acting_user and getattr(acting_user, 'is_superadmin', False))
    if not is_acting_super:
        return jsonify({'error': 'Forbidden: Only Super Administrators have authority to permanently delete users'}), 403

    u = db.session.get(User, user_id)
    if not u or u.role != 'ADMIN':
        return jsonify({'error': 'Admin user not found'}), 404

    # Requirement 4.5: Reject deletion of currently logged-in user
    if u.id == acting_user.id:
        return jsonify({'error': 'Forbidden: You cannot delete your own account'}), 403

    # Requirement 4.4: Reject deletion of Primary Admin / Super Admin
    if u.username == 'admin' or getattr(u, 'is_superadmin', False):
        return jsonify({'error': 'Forbidden: Primary Admin and Super Administrator accounts cannot be deleted'}), 403

    username = u.username
    email = u.email or 'N/A'
    user_pk = u.id

    try:
        # Invalidate active sessions before deletion so any concurrent requests are rejected
        u.auth_version = (u.auth_version or 1) + 999

        # Explicitly clean up related permissions
        UserPermission.query.filter_by(user_id=user_pk).delete()

        # Log admin audit action before deleting user record (preserves audit trail)
        log_admin_action(
            acting_user=acting_user,
            action='USER_DELETED',
            target_user=u,
            details=f"Permanently deleted admin user '{username}' (email: {email}, id: {user_pk})"
        )

        # Delete user record from database
        db.session.delete(u)
        db.session.commit()

        app.logger.info(f"Admin user '{username}' (id: {user_pk}) permanently deleted by '{acting_user.username}'.")
        return jsonify({
            'success': True,
            'message': f"Admin user '{username}' has been permanently deleted successfully.",
            'deleted_user_id': user_pk
        }), 200

    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error permanently deleting user {user_pk}: {e}")
        return jsonify({'error': 'An internal error occurred while deleting the user.'}), 500

@app.route('/api/admin/audit_logs', methods=['GET'])
@permission_required('users.view')
def api_admin_get_audit_logs():
    logs = AdminAuditLog.query.order_by(AdminAuditLog.created_at.desc()).limit(100).all()
    out = []
    for l in logs:
        out.append({
            'id': l.id,
            'acting_username': l.acting_username,
            'target_username': l.target_username,
            'action': l.action,
            'details': l.details,
            'created_at': l.created_at.strftime('%Y-%m-%d %H:%M:%S') if l.created_at else None
        })
    return jsonify({'success': True, 'logs': out})

@app.route('/api/admin_create_driver', methods=['POST'])
@any_permission_required('drivers.create', 'trucks.create')
def admin_create_driver():
    with assignment_coordination_guard():
        data = request.get_json(silent=True) or {}
        username = (data.get('username') or '').strip()
        password = data.get('password') or ''
        name = (data.get('name') or '').strip()
        if not username or not password or not name:
            return jsonify({'error': 'Missing fields'}), 400

        if User.query.filter_by(username=username).first():
            return jsonify({'error': 'Mobile number already exists'}), 400

        try:
            selected_tid, has_explicit_tid = _parse_optional_truck_id(data.get('truck_id'))
        except (ValueError, TypeError):
            return jsonify({'error': 'Invalid truck ID'}), 400

        if has_explicit_tid:
            trk = db.session.get(Truck, selected_tid)
            if not trk or not trk.is_active:
                return jsonify({
                    'success': False,
                    'error': f'Truck {selected_tid} is not an active available fleet truck.'
                }), 404
            conflicts = _find_conflicting_active_drivers(selected_tid)
            if conflicts:
                return _truck_conflict_error_response(selected_tid, conflicts)

        from werkzeug.security import generate_password_hash
        op_id = uuid.uuid4().hex
        generation_id = uuid.uuid4().hex
        rev = allocate_next_assignment_revision()
        try:
            new_driver = User(
                username=username,
                password_hash=generate_password_hash(password),
                role='DRIVER',
                truck_id=selected_tid if has_explicit_tid else None,
                name=name,
                is_active=True,
                generation_id=generation_id,
                assignment_revision=rev
            )
            db.session.add(new_driver)
            db.session.flush()

            led = DriverLifecycleLedger(
                generation_id=generation_id,
                driver_id=new_driver.id,
                is_active=True,
                last_revision=rev
            )
            db.session.add(led)

            if new_driver.truck_id is not None:
                stage_ok, stage_err = record_pending_rtdb_assignment(
                    new_driver.id,
                    new_driver.truck_id,
                    commit=False,
                    op_id=op_id,
                    status='COMMITTED',
                    generation_id=generation_id,
                    revision=rev,
                    action='CREATE'
                )
                if not stage_ok:
                    raise Exception(f"Failed to stage outbox for new driver {new_driver.id}: {stage_err}")

            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if has_explicit_tid:
                return jsonify({
                    'success': False,
                    'error': f'Truck {selected_tid} is already assigned to another active driver.',
                    'conflict': True,
                    'truck_id': selected_tid
                }), 409
            return jsonify({'error': 'Mobile number or driver constraint conflict', 'success': False}), 409
        except Exception as sql_err:
            db.session.rollback()
            app.logger.error(f"Database error during driver creation for username {username}: {sql_err}")
            return jsonify({
                'error': f'Database error during driver creation: {sql_err}',
                'success': False
            }), 500

        if new_driver.truck_id is not None:
            sync_ok, sync_err = set_driver_rtdb_assignment(new_driver.id, new_driver.truck_id)
            if not sync_ok:
                rec_ok, rec_err = record_pending_rtdb_assignment(
                    new_driver.id,
                    new_driver.truck_id,
                    last_error=sync_err,
                    commit=True,
                    op_id=op_id,
                    generation_id=generation_id,
                    revision=rev,
                    action='CREATE'
                )
                return jsonify({
                    'error': f'Driver created in database, but live tracking activation failed: {sync_err}. Access is temporarily suspended until synchronized.',
                    'success': False,
                    'pending_sync_recorded': rec_ok,
                    'id': new_driver.id,
                    'truck_id': new_driver.truck_id
                }), 502
            complete_assignment_intent(op_id, driver_id=new_driver.id, generation_id=generation_id, revision=rev)
            _clear_firebase_truck_stale_gps(new_driver.truck_id, clear_driver_meta=False)
            if not (app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False)):
                try:
                    id_token = get_firebase_token()
                    if id_token:
                        requests.patch(
                            f"{get_firebase_rtdb_url()}/trucks/{new_driver.truck_id}.json?{get_firebase_auth_param(id_token)}",
                            json={"driverName": new_driver.name or new_driver.username, "driverId": new_driver.id},
                            timeout=4
                        )
                except Exception:
                    pass

        return jsonify({'success': True, 'id': new_driver.id, 'truck_id': new_driver.truck_id})

@app.route('/api/admin_set_driver_truck', methods=['POST'])
@any_permission_required('drivers.assign_truck', 'drivers.edit', 'trucks.edit')
def admin_set_driver_truck():
    with assignment_coordination_guard():
        data = request.get_json(silent=True) or {}
        driver_id = data.get('driver_id')
        raw_truck_id = data.get('truck_id')

        try:
            driver = db.session.get(User, int(driver_id)) if driver_id else None
        except (ValueError, TypeError):
            driver = None
        if not driver or driver.role != 'DRIVER':
            return jsonify({'error': 'Driver not found'}), 404

        try:
            tid, has_tid = _parse_optional_truck_id(raw_truck_id)
        except (ValueError, TypeError):
            return jsonify({'error': 'Invalid truck ID'}), 400

        if has_tid:
            conflicts = _find_conflicting_active_drivers(tid, exclude_driver_id=driver.id)
            if conflicts:
                return _truck_conflict_error_response(tid, conflicts)

        old_truck = driver.truck_id
        if not driver.generation_id:
            driver.generation_id = uuid.uuid4().hex
        d_rev = allocate_next_assignment_revision()

        affected_drivers = {}
        if old_truck != tid:
            affected_drivers[str(driver.id)] = {
                'old_truck': old_truck,
                'target_truck': tid,
                'action': 'GRANT' if tid else 'REVOKE',
                'generation_id': driver.generation_id,
                'revision': d_rev
            }

        op_id = uuid.uuid4().hex

        # STEP 1: Persist durable operation intent in SQLite BEFORE first Firebase mutation
        stage_ok, stage_err = stage_assignment_intent(op_id, 'SET_TRUCK', affected_drivers, commit=True)
        if not stage_ok:
            return jsonify({'error': f'Failed to stage assignment intent: {stage_err}', 'success': False}), 500

        # STEP 2: Pre-Revoke RTDB assignment for driver BEFORE touching SQLite business records
        if old_truck != tid:
            d_ok, d_err = set_driver_rtdb_assignment(driver.id, None)
            if not d_ok:
                update_assignment_intent_status(op_id, 'FAILED', last_error=d_err)
                return jsonify({
                    'error': f'Failed to revoke previous live tracking assignment: {d_err}',
                    'success': False
                }), 502

        update_assignment_intent_status(op_id, 'REVOKED', commit=False)

        # STEP 3: Update SQLite business entities & commit
        try:
            if old_truck is not None and int(old_truck) > 0:
                _ensure_truck_record(old_truck, commit=False)
            if tid is not None:
                _ensure_truck_record(tid, commit=False)

            driver.truck_id = tid
            driver.assignment_revision = d_rev
            if old_truck != tid:
                upsert_driver_live_state(driver.id, truck_id=tid, status='offline', clear_coords=True, commit=False)
            d_led = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first()
            if not d_led:
                d_led = DriverLifecycleLedger(generation_id=driver.generation_id, driver_id=driver.id, is_active=True, last_revision=d_rev)
                db.session.add(d_led)
            else:
                d_led.last_revision = max(d_led.last_revision or 0, d_rev)

            # Handle customer stop routing updates safely
            if tid:
                if old_truck and old_truck != tid:
                    other_on_old = _find_conflicting_active_drivers(old_truck, exclude_driver_id=driver.id)
                    if not other_on_old:
                        Customer.query.filter_by(truck_id=old_truck).update({'truck_id': tid})
                elif not old_truck and driver.assigned_template_id:
                    t = db.session.get(SavedTemplate, driver.assigned_template_id)
                    if t and t.customers_json:
                        import json as _json
                        Customer.query.filter_by(truck_id=tid).delete()
                        db.session.flush()
                        cust_list = _json.loads(t.customers_json or '[]')
                        existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
                        max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
                        if max_id < 0:
                            max_id = 0
                        max_id_tracker = [max_id]
                        for c in cust_list:
                            raw_id = int(c['id'])
                            is_depot = (raw_id <= -1000 or c.get('name') == 'End Location / Depot')
                            cid = allocate_customer_id(raw_id, is_depot, tid, existing_ids, max_id_tracker)
                            new_cust = Customer(
                                id=cid, name=c['name'], phone=c.get('phone'), address=c.get('address'),
                                location_url=c.get('location_url'), lat=c['lat'], lng=c['lng'],
                                status='PENDING', truck_id=tid, stop_number=c.get('stop_number'),
                                confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
                                deliver_bag=bool(c.get('deliver_bag', False)),
                                customer_status=c.get('customer_status', 'ACTIVE')
                            )
                            db.session.add(new_cust)
            elif old_truck and not tid:
                other_on_old = _find_conflicting_active_drivers(old_truck, exclude_driver_id=driver.id)
                if not other_on_old:
                    Customer.query.filter_by(truck_id=old_truck).delete()
                if driver.assigned_template_id:
                    _safe_delete_unused_snapshot(driver.assigned_template_id)
                    driver.assigned_template_id = None

            update_assignment_intent_status(op_id, 'COMMITTED', commit=False)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            if old_truck != tid:
                set_driver_rtdb_assignment(driver.id, old_truck)
            return jsonify({
                'success': False,
                'error': f'Truck {tid} is already assigned to another active driver.',
                'conflict': True,
                'truck_id': tid
            }), 409
        except Exception as sql_err:
            db.session.rollback()
            restore_errors = []
            for aff_id_str, aff_info in affected_drivers.items():
                aff_id = int(aff_id_str)
                aff_truck = aff_info.get('old_truck')
                r_ok, r_err = set_driver_rtdb_assignment(aff_id, aff_truck)
                if not r_ok:
                    record_pending_rtdb_assignment(
                        aff_id, aff_truck, last_error=r_err, commit=True, op_id=op_id,
                        generation_id=aff_info.get('generation_id'), revision=aff_info.get('revision')
                    )
                    restore_errors.append(f"Driver {aff_id}: {r_err}")

            err_msg = f'Database error during reassignment: {sql_err}.'
            if restore_errors:
                err_msg += f" Firebase restoration failed for {', '.join(restore_errors)}. Outbox recovery queued."
            else:
                err_msg += " Pre-revoked live tracking assignments restored."
            return jsonify({
                'error': err_msg,
                'success': False,
                'pending_sync_recorded': bool(restore_errors)
            }), 500

        try:
            recompute_route_metrics()
        except Exception:
            pass

        # If clearing an earlier duplicate freed the last conflict, enforce DB unique index immediately
        _ensure_driver_truck_unique_index()

        # STEP 4: Grant New RTDB Assignment
        if tid is not None:
            grant_ok, grant_err = set_driver_rtdb_assignment(driver.id, tid)
            if not grant_ok:
                rec_ok, rec_err = record_pending_rtdb_assignment(
                    driver.id, tid, last_error=grant_err, commit=True, op_id=op_id,
                    generation_id=driver.generation_id, revision=d_rev, action='GRANT'
                )
                return jsonify({
                    'error': f'Database updated, but live tracking activation failed: {grant_err}. Access is temporarily suspended until synchronized.',
                    'success': False,
                    'pending_sync_recorded': rec_ok,
                    'truck_id': driver.truck_id
                }), 502
            else:
                complete_assignment_intent(op_id, commit=True)
        else:
            complete_assignment_intent(op_id, commit=True)

        # Legacy Firebase sync & stale GPS cleanup
        try:
            firebase_url = get_firebase_rtdb_url()
            id_token = get_firebase_token()
            if id_token:
                if old_truck and old_truck != driver.truck_id:
                    other_on_old = _find_conflicting_active_drivers(old_truck, exclude_driver_id=driver.id)
                    if not other_on_old:
                        _clear_firebase_truck_stale_gps(old_truck, id_token=id_token, clear_driver_meta=True)
                        requests.delete(f"{firebase_url}/routes/route_{old_truck}.json?{get_firebase_auth_param(id_token)}", timeout=4)
                if old_truck != driver.truck_id:
                    _clear_firebase_driver_stale_gps(driver.id, id_token=id_token)
                if driver.truck_id:
                    if old_truck != driver.truck_id:
                        _clear_firebase_truck_stale_gps(driver.truck_id, id_token=id_token, clear_driver_meta=False)
                    requests.patch(f"{firebase_url}/trucks/{driver.truck_id}.json?{get_firebase_auth_param(id_token)}", json={
                        "driverName": driver.name or driver.username,
                        "driverId": driver.id
                    }, timeout=4)
                    new_custs = Customer.query.filter_by(truck_id=driver.truck_id).all()
                    if new_custs:
                        r_key = f"route_{driver.truck_id}"
                        stops_payload = {}
                        for c in new_custs:
                            stops_payload[str(c.id)] = {
                                "name": c.name,
                                "address": c.address,
                                "phone": c.phone or '',
                                "lat": c.lat,
                                "lng": c.lng,
                                "sequence": c.stop_number,
                                "status": c.status or "PENDING",
                                "confirmation": c.confirmation,
                                "deliver_bag": bool(getattr(c, 'deliver_bag', False)),
                                "customer_status": getattr(c, 'customer_status', 'ACTIVE')
                            }
                        requests.put(f"{firebase_url}/routes/{r_key}.json?{get_firebase_auth_param(id_token)}", json={"stops": stops_payload}, timeout=4)
        except Exception as e:
            app.logger.warning(f"Legacy route sync warning: {e}")

        try:
            upsert_driver_live_state(driver.id, truck_id=driver.truck_id, status='offline', clear_coords=True, commit=True)
        except Exception:
            pass

        return jsonify({'success': True, 'truck_id': driver.truck_id})

@app.route('/api/admin_delete_driver/<int:driver_id>', methods=['DELETE', 'POST'])
@any_permission_required('drivers.delete', 'trucks.delete')
def admin_delete_driver(driver_id):
    with assignment_coordination_guard():
        driver = db.session.get(User, driver_id)
        if not driver or driver.role != 'DRIVER':
            return jsonify({'error': 'Driver not found'}), 404

        orig_truck_id = driver.truck_id
        op_id = uuid.uuid4().hex
        rev = allocate_next_assignment_revision()
        if not driver.generation_id:
            driver.generation_id = uuid.uuid4().hex
        driver.assignment_revision = rev

        led = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first()
        if not led:
            led = DriverLifecycleLedger(
                generation_id=driver.generation_id,
                driver_id=driver.id,
                is_active=True,
                last_revision=rev
            )
            db.session.add(led)
        led.is_active = False
        led.deleted_at = db.func.now()
        led.last_revision = rev

        # STEP 1: Durable intent persistence in SQLite BEFORE first Firebase mutation
        stage_ok, stage_err = stage_assignment_intent(
            op_id=op_id,
            mutation_type='DELETE_DRIVER',
            affected_drivers_map={
                str(driver.id): {
                    'old_truck': orig_truck_id,
                    'target_truck': None,
                    'action': 'DELETE',
                    'generation_id': driver.generation_id,
                    'revision': rev
                }
            },
            commit=True
        )
        if not stage_ok:
            return jsonify({'error': f'Failed to stage deletion intent: {stage_err}', 'success': False}), 500

        # STEP 2: Revoke RTDB assignment in Firebase first conditionally
        rev_ok, rev_err = set_driver_rtdb_assignment(driver.id, None)
        if not rev_ok:
            led.is_active = True
            led.deleted_at = None
            update_assignment_intent_status(op_id, 'FAILED', driver_id=driver.id, last_error=rev_err)
            return jsonify({
                'error': f'Failed to revoke live tracking assignment in Firebase: {rev_err}',
                'success': False
            }), 502

        update_assignment_intent_status(op_id, 'REVOKED', driver_id=driver.id, commit=False)

        if driver.assigned_template_id:
            _safe_delete_unused_snapshot(driver.assigned_template_id)

        try:
            id_token = get_firebase_token()
            if id_token:
                firebase_url = get_firebase_rtdb_url()
                import requests
                requests.delete(f"{firebase_url}/driver_locations/{driver.id}.json?{get_firebase_auth_param(id_token)}", timeout=4)
        except:
            pass
            
        # STEP 3: SQLite deletion & commit
        try:
            db.session.delete(driver)
            update_assignment_intent_status(op_id, 'COMMITTED', driver_id=driver_id, commit=False)
            db.session.commit()
        except Exception as sql_err:
            db.session.rollback()
            try:
                led_res = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first()
                if led_res:
                    led_res.is_active = True
                    led_res.deleted_at = None
                    db.session.commit()
            except Exception:
                pass

            if orig_truck_id is not None:
                restore_ok, restore_err = set_driver_rtdb_assignment(driver_id, orig_truck_id)
                if not restore_ok:
                    record_pending_rtdb_assignment(
                        driver_id, orig_truck_id, last_error=restore_err, commit=True, op_id=op_id,
                        generation_id=driver.generation_id, revision=rev, action='GRANT'
                    )
                    return jsonify({
                        'error': f'Database error during driver deletion: {sql_err}. Live tracking restoration failed ({restore_err}). Outbox recovery queued.',
                        'success': False,
                        'pending_sync_recorded': True
                    }), 500
            return jsonify({
                'error': f'Database error during driver deletion: {sql_err}. Deletion aborted and live tracking assignment restored.',
                'success': False
            }), 500

        # STEP 4: Completion
        complete_assignment_intent(op_id, driver_id=driver_id, generation_id=driver.generation_id, revision=rev, commit=True)
        if orig_truck_id is not None:
            _ensure_truck_record(orig_truck_id, commit=True)
            _clear_firebase_truck_stale_gps(orig_truck_id, clear_driver_meta=True)
        _ensure_driver_truck_unique_index()
        return jsonify({'success': True})

@app.route('/api/admin_sync_driver_assignments', methods=['POST'])
@any_permission_required('drivers.assign_truck', 'drivers.edit')
def admin_sync_driver_assignments():
    with assignment_coordination_guard():
        outbox_info = [{"id": o.id, "driver_id": o.driver_id, "target_truck": o.target_truck, "revision": o.revision, "status": o.status, "last_error": o.last_error} for o in AssignmentOutbox.query.all()]
        reconciled_count, pending_count = reconcile_pending_rtdb_assignments()
        success, msg = sync_all_driver_assignments_to_firebase(authorized_reconciliation=True)
        return jsonify({
            'success': success,
            'message': msg,
            'reconciled_pending': reconciled_count,
            'remaining_pending': pending_count,
            'outbox': outbox_info
        })

def _sync_active_stops_patch_to_firebase(truck_id, active_custs, fb_patch):
    """Best-effort RTDB sync for active route stop confirmation/deliver_bag updates."""
    if not fb_patch or truck_id is None:
        return True
    try:
        if app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS'):
            return True
        import requests as _req
        firebase_url = get_firebase_rtdb_url()
        id_token = get_firebase_token()
        if not id_token:
            return False
        existing_fb = _req.get(
            f"{firebase_url}/routes/route_{truck_id}/stops.json?{get_firebase_auth_param(id_token)}",
            timeout=6,
        )
        existing_val = existing_fb.json() if existing_fb.status_code == 200 else None
        has_valid_stops = (
            isinstance(existing_val, dict) and any(isinstance(v, dict) and v.get('name') for v in existing_val.values())
        ) or (
            isinstance(existing_val, list) and any(isinstance(v, dict) and v.get('name') for v in existing_val)
        )
        if has_valid_stops:
            res = _req.patch(
                f"{firebase_url}/routes/route_{truck_id}/stops.json?{get_firebase_auth_param(id_token)}",
                json=fb_patch,
                timeout=6,
            )
            return res.status_code == 200
        full_stops_payload = {}
        for c in (active_custs or []):
            if c.id is None or c.id < 0 or getattr(c, 'customer_status', 'ACTIVE') == 'INACTIVE':
                continue
            full_stops_payload[str(c.id)] = {
                "name": c.name,
                "address": c.address or '',
                "phone": c.phone or '',
                "lat": c.lat,
                "lng": c.lng,
                "sequence": c.stop_number,
                "status": c.status or "PENDING",
                "confirmation": c.confirmation or "NOT_CONFIRMED",
                "deliver_bag": bool(getattr(c, 'deliver_bag', False)),
                "customer_status": getattr(c, 'customer_status', 'ACTIVE') or "ACTIVE",
            }
        if not full_stops_payload:
            return True
        res = _req.put(
            f"{firebase_url}/routes/route_{truck_id}/stops.json?{get_firebase_auth_param(id_token)}",
            json=full_stops_payload,
            timeout=6,
        )
        return res.status_code == 200
    except Exception as fb_err:
        app.logger.warning(f"Active route Firebase sync error for truck {truck_id}: {fb_err}")
        return False


@app.route('/api/assign_driver', methods=['POST'])
@permission_required('routes.assign_driver')
def assign_driver():
    import json
    data = request.get_json(silent=True) or {}
    driver_id = data.get('driver_id')
    raw_truck_id = data.get('truck_id')
    route_key = data.get('route_key')
    assignment_id = data.get('assignment_id')
    confirmations = data.get('confirmations')  # optional dict
    deliver_bags = data.get('deliver_bags')  # optional dict

    # Explicit assignment-scoped Save & Assign: update the EXISTING DriverRouteAssignment
    # in-place instead of creating a new assignment or duplicate snapshot.
    if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
        with assignment_coordination_guard():
            try:
                aid = int(assignment_id)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'error': 'Invalid assignment_id'}), 400
            da = db.session.get(DriverRouteAssignment, aid)
            if not da:
                return jsonify({'success': False, 'error': 'Route assignment not found'}), 404
            if da.status == 'COMPLETED':
                return jsonify({'success': False, 'error': 'Historical completed routes are immutable and cannot be modified.'}), 409

            target_driver = None
            if driver_id is not None and str(driver_id).strip() not in ('', 'null', 'None'):
                try:
                    target_driver = db.session.get(User, int(driver_id))
                except (ValueError, TypeError):
                    target_driver = None
                if not target_driver or target_driver.role != 'DRIVER':
                    return jsonify({'success': False, 'error': 'Driver not found'}), 404

            refused_cancel_edit = []
            if da.status == 'IN_PROGRESS' and da.is_active_session:
                if target_driver and int(target_driver.id) != int(da.driver_id):
                    return jsonify({
                        'success': False,
                        'error': 'Cannot reassign an active in-progress route to a different driver.',
                        'code': 'ROUTE_ALREADY_IN_PROGRESS'
                    }), 409
                active_custs = Customer.query.filter_by(truck_id=da.truck_id).all() if da.truck_id is not None else []
                fb_patch = {}
                for c in active_custs:
                    if c.id < 0 or getattr(c, 'customer_status', 'ACTIVE') == 'INACTIVE':
                        continue
                    if confirmations is not None:
                        c_val = confirmations.get(str(c.id))
                        if c_val not in ['CONFIRMED', 'NOT_CONFIRMED', 'CANCELLED']:
                            c_val = 'NOT_CONFIRMED'
                        if c_val == 'CANCELLED' and c.status == 'COMPLETED':
                            refused_cancel_edit.append(c.id)
                        else:
                            c.confirmation = c_val
                            fb_patch[f"{c.id}/confirmation"] = c_val
                    if deliver_bags is not None:
                        bag_val = bool(deliver_bags.get(str(c.id), False))
                        c.deliver_bag = bag_val
                        fb_patch[f"{c.id}/deliver_bag"] = bag_val
                try:
                    db.session.commit()
                except Exception as e:
                    db.session.rollback()
                    app.logger.error(f"Active route update commit failed in assign_driver: {e}")
                    return jsonify({'success': False, 'error': 'Database commit failed while updating active route'}), 500
                fb_ok = True
                if fb_patch and da.truck_id is not None:
                    fb_ok = _sync_active_stops_patch_to_firebase(da.truck_id, active_custs, fb_patch)
                return jsonify({
                    'success': True,
                    'assignment_id': da.id,
                    'id': da.snapshot_template_id,
                    'updated_existing': True,
                    'firebase_synced': fb_ok,
                    'refused_cancel': refused_cancel_edit
                })

            # Upcoming / ASSIGNED route: update snapshot and assignment metadata in-place
            snap = db.session.get(SavedTemplate, da.snapshot_template_id) if da.snapshot_template_id else None
            if not snap:
                return jsonify({'success': False, 'error': 'Assigned route snapshot not found'}), 404

            if target_driver and int(target_driver.id) != int(da.driver_id):
                da.driver_id = target_driver.id
                if target_driver.truck_id is not None:
                    da.truck_id = int(target_driver.truck_id)

            try:
                snap_custs = json.loads(snap.customers_json or '[]')
            except Exception:
                snap_custs = []
            if isinstance(data.get('customers'), list):
                snap_custs = data.get('customers')

            for s in snap_custs:
                if not isinstance(s, dict):
                    continue
                try:
                    sid_int = int(s.get('id') or 0)
                except (ValueError, TypeError):
                    sid_int = 0
                if sid_int < 0 or (s.get('customer_status') or 'ACTIVE') == 'INACTIVE':
                    continue
                if confirmations is not None:
                    c_val = confirmations.get(str(sid_int))
                    if c_val not in ['CONFIRMED', 'NOT_CONFIRMED', 'CANCELLED']:
                        c_val = 'NOT_CONFIRMED'
                    if c_val == 'CANCELLED' and (s.get('status') or '').upper() == 'COMPLETED':
                        refused_cancel_edit.append(sid_int)
                    else:
                        s['confirmation'] = c_val
                if deliver_bags is not None:
                    s['deliver_bag'] = bool(deliver_bags.get(str(sid_int), False))

            snap.customers_json = json.dumps(snap_custs)
            if data.get('name'):
                snap.name = str(data.get('name'))
                da.route_name = str(data.get('name'))
            snap.created_at = db.func.now()
            db.session.commit()
            return jsonify({
                'success': True,
                'assignment_id': da.id,
                'id': snap.id,
                'updated_existing': True,
                'firebase_synced': True,
                'refused_cancel': refused_cancel_edit
            })

    truck_id = None
    if raw_truck_id is not None and str(raw_truck_id).strip() not in ('', 'None', 'null', 'unassigned'):
        try:
            truck_id = int(raw_truck_id)
        except Exception:
            return jsonify({'error': 'Invalid truck_id'}), 400

    # Assigning/updating an unassigned route requires route_key when truck_id is absent
    is_unassigned_route_op = (truck_id is None and bool(route_key))
    if truck_id is None and not route_key:
        return jsonify({'error': 'Missing truck_id'}), 400

    refused_cancel = []
    firebase_patch_data = {}

    def _apply_confirmations_and_bags(target_customers):
        if confirmations is not None or deliver_bags is not None:
            for c in target_customers:
                if c.id < 0:
                    continue  # Ignore depot rows
                if getattr(c, 'customer_status', 'ACTIVE') == 'INACTIVE':
                    continue

                if confirmations is not None:
                    c_val = confirmations.get(str(c.id))
                    if c_val not in ['CONFIRMED', 'NOT_CONFIRMED', 'CANCELLED']:
                        c_val = 'NOT_CONFIRMED'

                    if c_val == 'CANCELLED' and c.status == 'COMPLETED':
                        refused_cancel.append(c.id)
                    else:
                        c.confirmation = c_val
                        firebase_patch_data[f"{c.id}/confirmation"] = c_val

                if deliver_bags is not None:
                    bag_val = bool(deliver_bags.get(str(c.id), False))
                    c.deliver_bag = bag_val
                    firebase_patch_data[f"{c.id}/deliver_bag"] = bag_val

    # Unassigned confirmations-only update (no driver_id selected yet)
    if is_unassigned_route_op and not driver_id:
        ua_q = Customer.query.filter(Customer.truck_id.is_(None))
        if route_key:
            ua_q = ua_q.filter(Customer.deployed_route_key == str(route_key))
        ua_custs = ua_q.all()
        if not ua_custs:
            return jsonify({'error': 'Unassigned route not found'}), 404
        _apply_confirmations_and_bags(ua_custs)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'success': False, 'error': f"Database commit failed: {str(e)}"}), 500
        recompute_route_metrics()
        return jsonify({'success': True, 'unassigned': True, 'firebase_synced': True, 'refused_cancel': refused_cancel})

    driver = None
    unassigned_template_name = None
    if driver_id:
        with assignment_coordination_guard():
            try:
                driver = db.session.get(User, int(driver_id))
            except Exception:
                driver = None
            if not driver or driver.role != 'DRIVER':
                return jsonify({'error': 'Driver not found'}), 404

            # For unassigned route deployment -> retrieve driver's ACTUAL associated truck
            if truck_id is None:
                if driver.truck_id is None:
                    return jsonify({'error': 'Selected driver does not have an assigned truck configured.'}), 400
                truck_id = int(driver.truck_id)

            unassigned_to_bind = []
            if is_unassigned_route_op:
                ua_q = Customer.query.filter(Customer.truck_id.is_(None))
                if route_key:
                    ua_q = ua_q.filter(Customer.deployed_route_key == str(route_key))
                unassigned_to_bind = ua_q.order_by(Customer.stop_number.asc()).all()
                if not unassigned_to_bind:
                    return jsonify({'error': 'Unassigned route stops not found'}), 404

            # CRITICAL: If driver already has an IN_PROGRESS route, NEVER overwrite their active stops,
            # assigned_template_id, or Firebase live route; queue the new route as an upcoming ASSIGNED assignment.
            active_da = _get_active_in_progress_assignment(driver)
            if is_unassigned_route_op and unassigned_to_bind and active_da:
                ua_meta_row = Metadata.query.filter_by(key='unassigned_routes').first()
                if ua_meta_row and ua_meta_row.value:
                    try:
                        ua_list = json.loads(ua_meta_row.value)
                        matched_meta = next((u for u in ua_list if u.get('route_key') == route_key), None)
                        if matched_meta and matched_meta.get('template_name'):
                            unassigned_template_name = matched_meta.get('template_name')
                        remaining_ua = [u for u in ua_list if u.get('route_key') != route_key] if route_key else []
                        ua_meta_row.value = json.dumps(remaining_ua)
                    except Exception:
                        pass
                curr = Metadata.query.filter_by(key='current_template_id').first()
                src_tpl_id = int(curr.value) if (curr and curr.value and str(curr.value).isdigit()) else None
                t_name = unassigned_template_name
                if not t_name and src_tpl_id:
                    mt = db.session.get(SavedTemplate, src_tpl_id)
                    if mt:
                        t_name = mt.name
                if not t_name:
                    cn = Metadata.query.filter_by(key='current_template_name').first()
                    t_name = cn.value if (cn and cn.value) else f"Upcoming Route ({route_key})"
                _apply_confirmations_and_bags(unassigned_to_bind)
                up_custs = [{
                    'id': c.id, 'name': c.name, 'phone': c.phone, 'address': c.address,
                    'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng,
                    'status': 'PENDING', 'truck_id': truck_id, 'stop_number': c.stop_number,
                    'confirmation': c.confirmation if c.confirmation else 'NOT_CONFIRMED',
                    'deliver_bag': bool(getattr(c, 'deliver_bag', False)),
                    'customer_status': getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE',
                    'master_customer_id': getattr(c, 'master_customer_id', None)
                } for c in unassigned_to_bind]
                up_meta = {m.key: m.value for m in Metadata.query.all()}
                resp_payload, resp_code = _queue_upcoming_driver_assignment(
                    driver, truck_id, t_name, up_meta, up_custs, active_da, source_template_id=src_tpl_id
                )
                if resp_code == 200:
                    for c in unassigned_to_bind:
                        db.session.delete(c)
                    db.session.commit()
                    recompute_route_metrics()
                return jsonify(resp_payload), resp_code

            old_truck_id = driver.truck_id
            conflicts = _find_conflicting_active_drivers(truck_id, exclude_driver_id=driver.id)
            if conflicts:
                return _truck_conflict_error_response(truck_id, conflicts)

            # Monotonic revision and generation allocation
            if not driver.generation_id:
                driver.generation_id = uuid.uuid4().hex
            d_rev = allocate_next_assignment_revision()

            affected_drivers = {}
            if old_truck_id and old_truck_id != truck_id:
                affected_drivers[str(driver.id)] = {
                    'old_truck': old_truck_id,
                    'target_truck': truck_id,
                    'action': 'GRANT',
                    'generation_id': driver.generation_id,
                    'revision': d_rev
                }
            elif not old_truck_id:
                affected_drivers[str(driver.id)] = {
                    'old_truck': None,
                    'target_truck': truck_id,
                    'action': 'GRANT',
                    'generation_id': driver.generation_id,
                    'revision': d_rev
                }
            elif old_truck_id == truck_id:
                affected_drivers[str(driver.id)] = {
                    'old_truck': truck_id,
                    'target_truck': truck_id,
                    'action': 'GRANT',
                    'generation_id': driver.generation_id,
                    'revision': d_rev
                }

            op_id = uuid.uuid4().hex

            # STEP 1: Durable intent persistence in SQLite BEFORE first Firebase mutation
            stage_ok, stage_err = stage_assignment_intent(op_id, 'ASSIGN_DRIVER', affected_drivers, commit=True)
            if not stage_ok:
                return jsonify({'success': False, 'error': f"Failed to stage assignment intent: {stage_err}"}), 500

            # STEP 2: Pre-revocation in RTDB
            if old_truck_id and old_truck_id != truck_id:
                old_ok, old_err = set_driver_rtdb_assignment(driver.id, None)
                if not old_ok:
                    update_assignment_intent_status(op_id, 'FAILED', last_error=old_err)
                    return jsonify({'success': False, 'error': f"Failed to pre-revoke previous assignment for driver {driver.id}: {old_err}"}), 502

            update_assignment_intent_status(op_id, 'REVOKED', commit=False)

            # STEP 3: SQLite modifications & commit
            _ensure_truck_record(truck_id, commit=False)
            driver.truck_id = truck_id
            driver.assignment_revision = d_rev
            d_led = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first()
            if not d_led:
                d_led = DriverLifecycleLedger(generation_id=driver.generation_id, driver_id=driver.id, is_active=True, last_revision=d_rev)
                db.session.add(d_led)
            else:
                d_led.last_revision = max(d_led.last_revision or 0, d_rev)
                d_led.is_active = True

            if old_truck_id != truck_id:
                upsert_driver_live_state(driver.id, truck_id=truck_id, status='offline', clear_coords=True, commit=False)

            # Bind unassigned stops to the driver's actual truck preserving exact stop_number order
            if is_unassigned_route_op and unassigned_to_bind:
                Customer.query.filter_by(truck_id=truck_id).delete(synchronize_session=False)
                db.session.flush()
                for c in unassigned_to_bind:
                    c.truck_id = truck_id
                    c.deployed_route_key = None

                # Remove bound route from unassigned_routes metadata & register truck_id in workspace_truck_ids
                ua_meta_row = Metadata.query.filter_by(key='unassigned_routes').first()
                if ua_meta_row and ua_meta_row.value:
                    try:
                        ua_list = json.loads(ua_meta_row.value)
                        matched_meta = next((u for u in ua_list if u.get('route_key') == route_key), None)
                        if matched_meta and matched_meta.get('template_name'):
                            unassigned_template_name = matched_meta.get('template_name')
                        remaining_ua = [u for u in ua_list if u.get('route_key') != route_key] if route_key else []
                        ua_meta_row.value = json.dumps(remaining_ua)
                    except Exception:
                        pass

                ws_row = Metadata.query.filter_by(key='workspace_truck_ids').first()
                try:
                    cur_ws = json.loads(ws_row.value) if (ws_row and ws_row.value) else []
                except Exception:
                    cur_ws = []
                if truck_id not in cur_ws:
                    cur_ws.append(truck_id)
                if ws_row:
                    ws_row.value = json.dumps(cur_ws)
                else:
                    db.session.add(Metadata(key='workspace_truck_ids', value=json.dumps(cur_ws)))

            # Dedicated assigned instance for this driver
            ws_meta = Metadata.query.filter_by(key='workspace_truck_ids').first()
            ws_trucks = []
            if ws_meta and ws_meta.value:
                try:
                    ws_trucks = json.loads(ws_meta.value)
                except Exception:
                    ws_trucks = []

            curr = Metadata.query.filter_by(key='current_template_id').first()
            template_name = unassigned_template_name
            if not template_name and curr and curr.value and (not ws_trucks or truck_id in ws_trucks):
                try:
                    master_t = db.session.get(SavedTemplate, int(curr.value))
                except Exception:
                    master_t = None
                if master_t:
                    template_name = master_t.name
            if not template_name:
                curr_name_meta = Metadata.query.filter_by(key='current_template_name').first()
                if curr_name_meta and curr_name_meta.value:
                    template_name = curr_name_meta.value
            if not template_name:
                template_name = f"Route - {driver.name or driver.username} (Truck {truck_id})"

            customers_on_truck = Customer.query.filter_by(truck_id=truck_id).all()
            _apply_confirmations_and_bags(customers_on_truck)

            cust_rows = Customer.query.filter_by(truck_id=truck_id).order_by(Customer.stop_number.asc()).all()
            cust_list = [{
                'id': c.id, 'name': c.name, 'phone': c.phone, 'address': c.address,
                'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng,
                'status': c.status, 'truck_id': truck_id, 'stop_number': c.stop_number,
                'confirmation': c.confirmation if c.confirmation else 'NOT_CONFIRMED',
                'deliver_bag': bool(getattr(c, 'deliver_bag', False)),
                'customer_status': getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE',
                'master_customer_id': getattr(c, 'master_customer_id', None)
            } for c in cust_rows]
            meta_rows = Metadata.query.all()
            meta_dict = {m.key: m.value for m in meta_rows}

            new_snap_needed = True
            day_lbl = _extract_day_label(template_name)
            if driver.assigned_template_id:
                old_inst = db.session.get(SavedTemplate, driver.assigned_template_id)
                in_use_by_other = DriverRouteAssignment.query.filter(
                    DriverRouteAssignment.driver_id == driver.id,
                    DriverRouteAssignment.snapshot_template_id == driver.assigned_template_id,
                    DriverRouteAssignment.day_label != day_lbl,
                    DriverRouteAssignment.status.in_(['ASSIGNED', 'IN_PROGRESS'])
                ).first()
                if old_inst and getattr(old_inst, 'is_assigned_instance', False) and not in_use_by_other:
                    old_inst.name = template_name
                    old_inst.metadata_json = json.dumps(meta_dict)
                    old_inst.customers_json = json.dumps(cust_list)
                    new_snap_needed = False
            if new_snap_needed:
                auto_t = SavedTemplate(
                    name=template_name,
                    metadata_json=json.dumps(meta_dict),
                    customers_json=json.dumps(cust_list),
                    is_assigned_instance=True
                )
                db.session.add(auto_t)
                db.session.flush()
                driver.assigned_template_id = auto_t.id

            # Record/update independent DriverRouteAssignment without overwriting another active IN_PROGRESS route
            new_route_sess_id = uuid.uuid4().hex
            other_in_progress = DriverRouteAssignment.query.filter(
                DriverRouteAssignment.driver_id == driver.id,
                DriverRouteAssignment.day_label != day_lbl,
                DriverRouteAssignment.status == 'IN_PROGRESS',
                DriverRouteAssignment.is_active_session == True
            ).first()
            existing_da = DriverRouteAssignment.query.filter(
                DriverRouteAssignment.driver_id == driver.id,
                DriverRouteAssignment.day_label == day_lbl,
                DriverRouteAssignment.status.in_(['ASSIGNED', 'IN_PROGRESS'])
            ).first()
            if existing_da:
                existing_da.truck_id = truck_id
                existing_da.snapshot_template_id = driver.assigned_template_id
                existing_da.route_name = template_name
                if not other_in_progress:
                    existing_da.status = 'IN_PROGRESS'
                    existing_da.route_session_id = new_route_sess_id
                    existing_da.is_active_session = True
                    existing_da.started_at = datetime.datetime.now(datetime.timezone.utc)
                    if not existing_da.route_date:
                        existing_da.route_date = existing_da.started_at.strftime('%Y-%m-%d')
            else:
                now_assign_dt = datetime.datetime.now(datetime.timezone.utc)
                db.session.add(DriverRouteAssignment(
                    driver_id=driver.id,
                    truck_id=truck_id,
                    day_label=day_lbl,
                    source_template_id=int(curr.value) if (curr and curr.value and str(curr.value).isdigit()) else None,
                    snapshot_template_id=driver.assigned_template_id,
                    route_name=template_name,
                    status='ASSIGNED' if other_in_progress else 'IN_PROGRESS',
                    route_date=now_assign_dt.strftime('%Y-%m-%d'),
                    route_session_id=None if other_in_progress else new_route_sess_id,
                    is_active_session=False if other_in_progress else True,
                    started_at=None if other_in_progress else now_assign_dt
                ))
            drv_live = db.session.get(DriverLiveState, driver.id)
            if drv_live and not other_in_progress:
                drv_live.active_route_session_id = new_route_sess_id
                drv_live.completed_route_session_id = None
                drv_live.completed_token_jti = None
                drv_live.route_completed_at = 0

            # Advance intent status to COMMITTED in same SQLite transaction
            update_assignment_intent_status(op_id, 'COMMITTED', commit=False)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                if old_truck_id != truck_id:
                    set_driver_rtdb_assignment(driver.id, old_truck_id)
                return jsonify({
                    'success': False,
                    'error': f'Truck {truck_id} is already assigned to another active driver.',
                    'conflict': True,
                    'truck_id': truck_id
                }), 409
            except Exception as e:
                db.session.rollback()
                restore_errors = []
                for aff_id_str, aff_info in affected_drivers.items():
                    aff_id = int(aff_id_str)
                    aff_truck = aff_info.get('old_truck')
                    r_ok, r_err = set_driver_rtdb_assignment(aff_id, aff_truck)
                    if not r_ok:
                        record_pending_rtdb_assignment(
                            aff_id, aff_truck, last_error=r_err, commit=True, op_id=op_id,
                            generation_id=aff_info.get('generation_id'), revision=aff_info.get('revision')
                        )
                        restore_errors.append(f"Driver {aff_id}: {r_err}")

                err_msg = f"Database commit failed: {str(e)}."
                if restore_errors:
                    err_msg += f" Firebase restoration failed for {', '.join(restore_errors)}. Outbox recovery queued."
                else:
                    err_msg += " Pre-revoked live tracking assignments restored."
                return jsonify({
                    'success': False,
                    'error': err_msg,
                    'pending_sync_recorded': bool(restore_errors)
                }), 500

            # STEP 4: Grant in RTDB
            grant_ok, grant_err = set_driver_rtdb_assignment(driver.id, truck_id)
            if not grant_ok:
                rec_ok, rec_err = record_pending_rtdb_assignment(
                    driver.id, truck_id, last_error=grant_err, commit=True, op_id=op_id,
                    generation_id=driver.generation_id, revision=d_rev, action='GRANT'
                )
                return jsonify({
                    'success': False,
                    'error': f"Driver assignment committed to database, but Firebase RTDB sync failed: {grant_err}",
                    'pending_sync_recorded': rec_ok
                }), 502
            else:
                complete_assignment_intent(op_id, commit=True)

            if old_truck_id and old_truck_id != truck_id:
                _clear_firebase_truck_stale_gps(old_truck_id, clear_driver_meta=True)
            if old_truck_id != truck_id:
                _clear_firebase_truck_stale_gps(truck_id, clear_driver_meta=False)
                _clear_firebase_driver_stale_gps(driver.id)
    else:
        customers_on_truck = Customer.query.filter_by(truck_id=truck_id).all()
        _apply_confirmations_and_bags(customers_on_truck)
        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            return jsonify({'success': False, 'error': f"Database commit failed: {str(e)}"}), 500
    
    firebase_synced = True
    try:
        import requests
        firebase_url = get_firebase_rtdb_url()
        id_token = get_firebase_token()
        if id_token:
            all_truck_custs = Customer.query.filter_by(truck_id=truck_id).order_by(Customer.stop_number.asc()).all()
            full_stops_payload = {}
            for c in all_truck_custs:
                full_stops_payload[str(c.id)] = {
                    "name": c.name,
                    "address": c.address or '',
                    "phone": c.phone or '',
                    "lat": c.lat,
                    "lng": c.lng,
                    "sequence": c.stop_number,
                    "status": c.status or "PENDING",
                    "confirmation": c.confirmation or "NOT_CONFIRMED",
                    "deliver_bag": bool(getattr(c, 'deliver_bag', False)),
                    "customer_status": getattr(c, 'customer_status', 'ACTIVE') or "ACTIVE"
                }

            if driver and full_stops_payload:
                # Full PUT guarantees the driver app always receives complete stop objects (name, lat, lng, status, confirmation, deliver_bag)
                res = requests.put(f"{firebase_url}/routes/route_{truck_id}.json?{get_firebase_auth_param(id_token)}", json={"stops": full_stops_payload})
                if res.status_code != 200:
                    firebase_synced = False
                requests.patch(f"{firebase_url}/trucks/{truck_id}.json?{get_firebase_auth_param(id_token)}", json={
                    "driverName": driver.name or driver.username,
                    "driverId": driver.id,
                    "routeCompleted": False
                })
            elif firebase_patch_data:
                # Verify existing Firebase stops have full stop objects; if empty/missing, write full stops instead of broken partial patches
                existing_fb = requests.get(f"{firebase_url}/routes/route_{truck_id}/stops.json?{get_firebase_auth_param(id_token)}", timeout=6)
                existing_val = existing_fb.json() if existing_fb.status_code == 200 else None
                has_valid_stops = False
                if isinstance(existing_val, dict):
                    has_valid_stops = any(isinstance(v, dict) and v.get('name') for v in existing_val.values())
                elif isinstance(existing_val, list):
                    has_valid_stops = any(isinstance(v, dict) and v.get('name') for v in existing_val)

                if has_valid_stops:
                    res = requests.patch(f"{firebase_url}/routes/route_{truck_id}/stops.json?{get_firebase_auth_param(id_token)}", json=firebase_patch_data)
                elif full_stops_payload:
                    res = requests.put(f"{firebase_url}/routes/route_{truck_id}.json?{get_firebase_auth_param(id_token)}", json={"stops": full_stops_payload})
                else:
                    res = None
                if res is not None and res.status_code != 200:
                    firebase_synced = False
        else:
            firebase_synced = False
    except Exception as fb_err:
        print("assign_driver Firebase sync error:", fb_err)
        firebase_synced = False
            
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Final commit failed in assign_driver: {e}")
        return jsonify({'success': False, 'error': f"Failed to persist route assignment: {str(e)}"}), 500

    try:
        recompute_route_metrics()
    except Exception as e:
        app.logger.warning(f"recompute_route_metrics failed after assign_driver: {e}")
    
    return jsonify({
        'success': True,
        'truck_id': truck_id,
        'driver_id': driver.id if driver else None,
        'driver_name': (driver.name or driver.username) if driver else None,
        'firebase_synced': firebase_synced,
        'refused_cancel': refused_cancel
    })



@app.route('/driver')
def driver_view():
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        if request.is_json or request.headers.get('Accept', '').startswith('application/json'):
            return jsonify({'error': 'Unauthorized: Login required'}), 401
        return redirect(url_for('login', next='/driver'))
    if caller.role not in ('DRIVER', 'ADMIN'):
        return jsonify({'error': 'Forbidden: Driver or Admin access required'}), 403
    resp = make_response(render_template('driver_view.html'))
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    return resp

def build_live_drivers_summary():
    """Return active driver roster and route template assignments in 2 indexed queries (zero N+1 lookups)."""
    drivers = User.query.filter_by(role='DRIVER', is_active=True).order_by(User.truck_id.asc(), User.id.asc()).all()
    active_assignments = DriverRouteAssignment.query.filter_by(
        status='IN_PROGRESS', is_active_session=True
    ).all()
    active_da_by_driver = {da.driver_id: da for da in active_assignments}
    tmpl_ids = {d.assigned_template_id for d in drivers if getattr(d, 'assigned_template_id', None)}
    tmpl_ids.update({da.snapshot_template_id for da in active_assignments if da.snapshot_template_id})
    tmpl_names = {}
    if tmpl_ids:
        rows = db.session.query(SavedTemplate.id, SavedTemplate.name).filter(SavedTemplate.id.in_(list(tmpl_ids))).all()
        tmpl_names = {tid: tname for tid, tname in rows}
    drivers_data = []
    for d in drivers:
        active_da = active_da_by_driver.get(d.id)
        atid = (active_da.snapshot_template_id if (active_da and active_da.snapshot_template_id) else getattr(d, 'assigned_template_id', None))
        if active_da and active_da.route_name:
            assigned_name = active_da.route_name
        else:
            assigned_name = tmpl_names.get(atid, "No Route Assigned") if atid else "No Route Assigned"
        drivers_data.append({
            'id': d.id,
            'username': d.username,
            'name': d.name,
            'truck_id': d.truck_id,
            'assigned_template_id': atid,
            'assigned_template_name': assigned_name,
            'active_assignment_id': active_da.id if active_da else None,
            'active_route_session_id': active_da.route_session_id if active_da else None
        })
    return drivers_data


def sync_firebase_to_sql(template_id=None, force=False):
    global _last_fb_route_sync_ts
    try:
        if not force and not app.config.get('TESTING') and template_id is None:
            now_mono = time.monotonic()
            with _fb_sync_throttle_lock:
                if (now_mono - _last_fb_route_sync_ts) < 5.0:
                    return
                _last_fb_route_sync_ts = now_mono

        firebase_url = get_firebase_rtdb_url()
        id_token = get_firebase_token()
        if not id_token:
            return
        
        # Determine which truck IDs we need to sync
        truck_ids_to_sync = None
        if template_id:
            drivers = User.query.filter_by(assigned_template_id=template_id).all()
            truck_ids_to_sync = [str(d.truck_id) for d in drivers] if drivers else []
        else:
            # Only sync trucks belonging to active assigned drivers
            active_drivers = User.query.filter(User.role == 'DRIVER', User.assigned_template_id != None, User.truck_id != None).all()
            active_trucks = set(str(d.truck_id) for d in active_drivers if d.truck_id is not None)
            
            # If current workspace is editing a template, do not sync template workspace trucks from Firebase
            curr_tmpl = Metadata.query.filter_by(key='current_template_id').first()
            is_from_tmpl = Metadata.query.filter_by(key='is_from_template').first()
            if curr_tmpl and curr_tmpl.value and is_from_tmpl and is_from_tmpl.value == 'false':
                ws_meta = Metadata.query.filter_by(key='workspace_truck_ids').first()
                if ws_meta and ws_meta.value:
                    try:
                        ws_trucks = set(str(x) for x in json.loads(ws_meta.value))
                        active_trucks = active_trucks - ws_trucks
                    except:
                        pass
            truck_ids_to_sync = list(active_trucks)
        
        res = _fb_http_get(f"{firebase_url}/routes.json?{get_firebase_auth_param(id_token)}", timeout=4)
        if res.status_code == 200:
            routes_data = res.json()
            if routes_data:
                for route_key, route_info in routes_data.items():
                    if not route_key.startswith('route_'): continue
                    tid_str = route_key.split('_')[1]
                    if truck_ids_to_sync is not None and tid_str not in truck_ids_to_sync:
                        continue
                    
                    try:
                        truck_id_int = int(tid_str)
                    except:
                        continue
                        
                    stops = route_info.get('stops')
                    if stops:
                        fb_monotonic_push = {}
                        for stop_id_str, stop_data in stops.items():
                            try:
                                stop_id = int(stop_id_str)
                            except:
                                continue
                            
                            if stop_id < 0:
                                continue
                            
                            c = db.session.get(Customer, stop_id)
                            if not c or c.truck_id != truck_id_int:
                                stop_name = stop_data.get('name', '').strip()
                                if stop_name:
                                    c = Customer.query.filter_by(truck_id=truck_id_int, name=stop_name).first()
                                    
                            if c:
                                fb_status = stop_data.get('status')
                                fb_conf = stop_data.get('confirmation')
                                fb_bag = stop_data.get('deliver_bag')
                                fb_cust_status = stop_data.get('customer_status')
                                fb_seq = stop_data.get('sequence')
                                fb_lat = stop_data.get('lat')
                                fb_lng = stop_data.get('lng')
                                fb_addr = stop_data.get('address')
                                
                                sql_st = (c.status or 'PENDING').upper()
                                if fb_status in ('PENDING', 'COMPLETED', 'SKIPPED') and sql_st != fb_status:
                                    # Monotonic progression: never allow stale Firebase PENDING to revert COMPLETED/SKIPPED in SQLite
                                    if sql_st in ('COMPLETED', 'SKIPPED') and fb_status == 'PENDING':
                                        fb_monotonic_push[f"{c.id}/status"] = sql_st
                                    else:
                                        c.status = fb_status
                                if fb_conf and c.confirmation != fb_conf:
                                    c.confirmation = fb_conf
                                if fb_bag is not None and bool(getattr(c, 'deliver_bag', False)) != bool(fb_bag):
                                    c.deliver_bag = bool(fb_bag)
                                if fb_cust_status and getattr(c, 'customer_status', None) != fb_cust_status:
                                    c.customer_status = fb_cust_status
                                if fb_seq is not None:
                                    try:
                                        seq_int = int(fb_seq)
                                        if seq_int > 0 and c.stop_number != seq_int:
                                            c.stop_number = seq_int
                                    except (ValueError, TypeError):
                                        pass
                                if fb_lat is not None and fb_lng is not None:
                                    try:
                                        lat_f = float(fb_lat)
                                        lng_f = float(fb_lng)
                                        if (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0
                                                and (abs(lat_f) > 0.0001 or abs(lng_f) > 0.0001)):
                                            if c.lat != lat_f or c.lng != lng_f:
                                                c.lat = lat_f
                                                c.lng = lng_f
                                    except (ValueError, TypeError):
                                        pass
                                if fb_addr and str(fb_addr).strip() and c.address != fb_addr:
                                    c.address = fb_addr
                        if fb_monotonic_push:
                            try:
                                _fb_http_patch(
                                    f"{firebase_url}/routes/route_{truck_id_int}/stops.json?{get_firebase_auth_param(id_token)}",
                                    fb_monotonic_push,
                                    timeout=3
                                )
                            except Exception:
                                pass

                # Keep driver-assigned instance SavedTemplates in sync with updated stop coordinates
                try:
                    for t in SavedTemplate.query.filter_by(is_assigned_instance=True).all():
                        if t.customers_json:
                            t_custs = json.loads(t.customers_json)
                            t_changed = False
                            for tc in t_custs:
                                tc_name = tc.get('name', '').strip()
                                for rk, rinfo in routes_data.items():
                                    if not rk.startswith('route_'): continue
                                    r_stops = rinfo.get('stops', {})
                                    for sid, sdata in r_stops.items():
                                        if sdata and sdata.get('name', '').strip() == tc_name:
                                            s_lat = sdata.get('lat')
                                            s_lng = sdata.get('lng')
                                            s_addr = sdata.get('address')
                                            if s_lat is not None and s_lng is not None:
                                                if tc.get('lat') != s_lat or tc.get('lng') != s_lng:
                                                    tc['lat'] = s_lat
                                                    tc['lng'] = s_lng
                                                    if s_addr: tc['address'] = s_addr
                                                    t_changed = True
                            if t_changed:
                                t.customers_json = json.dumps(t_custs)
                except Exception as te:
                    print("Error syncing SavedTemplates in sync_firebase_to_sql:", te)

                db.session.commit()
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        print("Error syncing Firebase to SQL inside get_data:", e)

def _resolve_isolated_assignment_target(assignment_id=None, template_id=None):
    """Resolve an explicit assignment_id or template_id without falling back to unrelated routes."""
    da = None
    snap = None
    if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
        try:
            aid = int(assignment_id)
        except (ValueError, TypeError):
            return None, None, ({'error': 'Invalid assignment_id'}, 400)
        da = db.session.get(DriverRouteAssignment, aid)
        if not da:
            return None, None, ({'error': 'Route assignment not found'}, 404)
        if template_id is not None and str(template_id).strip() not in ('', 'null', 'None'):
            try:
                tid = int(template_id)
            except (ValueError, TypeError):
                return None, None, ({'error': 'Invalid template_id'}, 400)
            if da.snapshot_template_id and int(da.snapshot_template_id) != tid:
                return None, None, ({'error': 'Ambiguous route identity: assignment_id does not match template_id'}, 400)
        snap = db.session.get(SavedTemplate, da.snapshot_template_id) if da.snapshot_template_id else None
        return da, snap, None

    if template_id is not None and str(template_id).strip() not in ('', 'null', 'None'):
        try:
            tid = int(template_id)
        except (ValueError, TypeError):
            return None, None, ({'error': 'Invalid template_id'}, 400)
        snap = db.session.get(SavedTemplate, tid)
        if not snap:
            return None, None, ({'error': 'Saved template not found'}, 404)
        if getattr(snap, 'is_assigned_instance', False):
            da = DriverRouteAssignment.query.filter_by(snapshot_template_id=snap.id).first()
        return da, snap, None

    return None, None, None


def _build_snapshot_data_response(da, snap, metadata, start_coords, end_coords):
    """Build /api/data JSON payload strictly from an isolated SavedTemplate snapshot (never mixing live Customer rows)."""
    snap_meta = {}
    if snap and snap.metadata_json:
        try:
            snap_meta = json.loads(snap.metadata_json or '{}')
        except Exception:
            snap_meta = {}

    s_coords = start_coords
    e_coords = end_coords
    try:
        if snap_meta.get('start_coords'):
            s_coords = json.loads(snap_meta['start_coords']) or s_coords
        elif snap_meta.get('start_coord'):
            s_coords = [snap_meta['start_coord']]
    except Exception:
        pass
    try:
        if snap_meta.get('end_coords'):
            e_coords = json.loads(snap_meta['end_coords']) or e_coords
        elif snap_meta.get('end_coord'):
            e_coords = [snap_meta['end_coord']]
    except Exception:
        pass

    raw_stops = []
    if snap and snap.customers_json:
        try:
            raw_stops = json.loads(snap.customers_json or '[]')
        except Exception:
            raw_stops = []

    drv = db.session.get(User, da.driver_id) if da else None
    eff_truck = (drv.truck_id if (drv and drv.truck_id is not None) else (da.truck_id if da else None))
    route_key = f"assignment_{da.id}" if da else f"template_{snap.id if snap else 0}"

    customers = []
    route_ids = []
    class _StopObj:
        pass
    stop_objs = []
    sorted_stops = sorted(
        [s for s in raw_stops if isinstance(s, dict)],
        key=lambda x: (x.get('stop_number') is None, x.get('stop_number') or 0)
    )
    for idx, s in enumerate(sorted_stops):
        sid = s.get('id')
        try:
            sid_int = int(sid) if sid is not None else (idx + 1)
        except Exception:
            sid_int = idx + 1
        seq = s.get('stop_number') if s.get('stop_number') is not None else (idx + 1)
        item = {
            'id': sid_int,
            'name': s.get('name', 'Stop'),
            'phone': s.get('phone') or '',
            'address': s.get('address') or '',
            'location_url': s.get('location_url') or '',
            'lat': s.get('lat'),
            'lng': s.get('lng'),
            'status': s.get('status') or 'PENDING',
            'truck': eff_truck,
            'stop_number': seq,
            'route_key': route_key,
            'assignment_id': da.id if da else None,
            'confirmation': s.get('confirmation') or 'NOT_CONFIRMED',
            'deliver_bag': bool(s.get('deliver_bag', False)),
            'customer_status': s.get('customer_status') or 'ACTIVE',
            'geocode_quality': s.get('geocode_quality') or 'UNKNOWN',
            'coord_source': s.get('coord_source') or 'UNKNOWN',
            'is_manually_corrected': bool(s.get('is_manually_corrected', False)),
        }
        customers.append(item)
        route_ids.append(sid_int)
        obj = _StopObj()
        obj.id = sid_int
        obj.name = item['name']
        obj.stop_number = seq
        obj.lat = item['lat']
        obj.lng = item['lng']
        obj.status = item['status']
        obj.confirmation = item['confirmation']
        obj.deliver_bag = item['deliver_bag']
        obj.customer_status = item['customer_status']
        stop_objs.append(obj)

    s_coord = s_coords[0] if s_coords else '23.0225, 72.5714'
    e_coord = e_coords[0] if e_coords else '23.0225, 72.5714'
    det = _compute_metrics_for_stops_detailed(stop_objs, s_coord, end_coord_str=e_coord, route_key=route_key)
    m_status = det.get('status', 'UNAVAILABLE')
    t_dist = det.get('distance_m') if m_status == 'OK' else None
    t_time = det.get('duration_s') if m_status == 'OK' else None

    route_name = (da.route_name if da and da.route_name else (snap.name if snap else 'Assigned Route'))
    route_groups = [{
        'route_key': route_key,
        'assignment_id': da.id if da else None,
        'is_assigned': bool(da),
        'status': da.status if da else 'TEMPLATE',
        'truck_id': eff_truck,
        'driver_id': drv.id if drv else (da.driver_id if da else None),
        'driver_name': (drv.name or drv.username) if drv else None,
        'template_id': snap.id if snap else None,
        'template_name': route_name,
        'distance_m': int(t_dist) if t_dist is not None else None,
        'duration_s': int(t_time) if t_time is not None else None,
        'drive_duration_s': det.get('drive_duration_s'),
        'service_duration_s': det.get('service_duration_s'),
        'metrics_provider': det.get('provider'),
        'metrics_status': m_status,
        'metrics_error': det.get('error'),
        'start_coord': s_coord,
        'end_coord': e_coord,
    }] if customers else []

    metrics_summary = {
        'status': m_status if route_groups else 'EMPTY',
        'total_distance_m': int(t_dist) if t_dist is not None else None,
        'avg_duration_s': int(t_time) if t_time is not None else None,
        'total_drive_duration_s': det.get('drive_duration_s') if m_status == 'OK' else None,
        'total_service_duration_s': det.get('service_duration_s') if m_status == 'OK' else None,
        'route_count': len(route_groups),
        'calculated_count': 1 if (route_groups and m_status == 'OK') else 0,
        'unavailable_count': 1 if (route_groups and m_status == 'UNAVAILABLE') else 0,
        'providers': [det.get('provider')] if (route_groups and det.get('provider') and det.get('provider') != 'none') else [],
        'error': det.get('error') if m_status == 'UNAVAILABLE' else None,
    }

    return jsonify({
        'customers': customers,
        'identical_coord_warnings': [],
        'routes': [route_ids] if route_ids else [],
        'route_groups': route_groups,
        'route_times': [int(t_time) if t_time is not None else 0] if route_groups else [],
        'route_distances': [int(t_dist) if t_dist is not None else 0] if route_groups else [],
        'metrics_summary': metrics_summary,
        'start_coords': s_coords,
        'end_coords': e_coords,
        'driver_tokens': {},
        'drivers': build_live_drivers_summary(),
        'assigned_count': 1 if (da and route_groups) else 0,
        'unassigned_count': 0 if da else (1 if route_groups else 0),
        'is_from_template': False,
        'current_template_id': str(snap.id) if snap else None,
        'current_template_name': route_name,
        'editing_assignment_id': da.id if da else None,
        'editing_assignment_status': da.status if da else None,
        'isolated_snapshot': True,
        'active_deployment': None,
        'outlier_warnings': [],
    })


@app.route('/api/data')
@login_required
def get_data():
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401

    assignment_id = request.args.get('assignment_id')
    template_id = request.args.get('template_id')
    req_truck_id = request.args.get('truck_id')

    if caller.role == 'DRIVER':
        if not caller.truck_id:
            return jsonify({'customers': [], 'routes': {}, 'start_coords': ['23.0225, 72.5714'], 'end_coords': ['23.0225, 72.5714'], 'start_coord': '23.0225, 72.5714', 'end_coord': '23.0225, 72.5714'})
        if req_truck_id is not None and str(req_truck_id).strip() != '':
            try:
                if int(req_truck_id) != int(caller.truck_id):
                    return jsonify({'error': 'Forbidden: Access limited to assigned truck'}), 403
            except (ValueError, TypeError):
                return jsonify({'error': 'Forbidden: Access limited to assigned truck'}), 403
        req_truck_id = caller.truck_id
        template_id = None
        assignment_id = None
    elif caller.role == 'ADMIN' and not getattr(caller, 'is_superadmin', False):
        if not (user_has_permission(caller, 'routes.view') or 
                user_has_permission(caller, 'routes.view_details') or 
                user_has_permission(caller, 'tracking.view_map') or 
                user_has_permission(caller, 'routes.generate_view')):
            return jsonify({'error': 'Forbidden: You do not have permission to view route data'}), 403
    
    # Sync LIVE data from Firebase to SQL before returning
    sync_firebase_to_sql(template_id)

    metadata_rows = Metadata.query.all()
    metadata = {row.key: row.value for row in metadata_rows}
    
    import json
    
    # Fallback to single string for legacy database compatibility
    if 'start_coords' in metadata:
        start_coords = json.loads(metadata['start_coords'])
    elif 'start_coord' in metadata:
        start_coords = [metadata['start_coord']]
    else:
        start_coords = ['23.0225, 72.5714']
        
    if not start_coords:
        start_coords = ['23.0225, 72.5714']
        
    if 'end_coords' in metadata:
        end_coords = json.loads(metadata['end_coords'])
    elif 'end_coord' in metadata:
        end_coords = [metadata['end_coord']]
    else:
        end_coords = ['23.0225, 72.5714']

    if not end_coords:
        end_coords = ['23.0225, 72.5714']

    # Route-identity isolation: when assignment_id or template_id is requested by Admin,
    # NEVER let truck_id hijack the query to return another route (such as an ongoing IN_PROGRESS route).
    if caller.role != 'DRIVER' and (assignment_id or template_id):
        da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, template_id)
        if err_resp:
            return jsonify(err_resp[0]), err_resp[1]
        if da_target:
            if da_target.status == 'IN_PROGRESS' and da_target.is_active_session:
                drv_t = db.session.get(User, da_target.driver_id)
                eff_tid = drv_t.truck_id if (drv_t and drv_t.truck_id is not None) else da_target.truck_id
                if eff_tid is None:
                    return _build_snapshot_data_response(da_target, snap_target, metadata, start_coords, end_coords)
                req_truck_id = eff_tid
                template_id = None
            else:
                return _build_snapshot_data_response(da_target, snap_target, metadata, start_coords, end_coords)
        elif snap_target:
            legacy_drivers = User.query.filter_by(assigned_template_id=snap_target.id).all()
            if not legacy_drivers:
                return _build_snapshot_data_response(None, snap_target, metadata, start_coords, end_coords)
            req_truck_id = None
        
    unassigned_meta_list = []
    if 'unassigned_routes' in metadata and metadata['unassigned_routes']:
        try:
            unassigned_meta_list = json.loads(metadata['unassigned_routes'])
        except Exception:
            unassigned_meta_list = []
    ua_keys_filter = [
        u.get('route_key') for u in unassigned_meta_list
        if isinstance(u, dict) and u.get('route_key')
    ]

    query = Customer.query
    ws_trucks_filter = None
    if req_truck_id:
        try:
            query = query.filter(Customer.truck_id == int(req_truck_id))
        except Exception:
            pass
    elif template_id:
        drivers = User.query.filter_by(assigned_template_id=template_id).all()
        truck_ids = [d.truck_id for d in drivers if d.truck_id is not None] if drivers else [-1]
        query = query.filter(Customer.truck_id.in_(truck_ids))
    elif 'workspace_truck_ids' in metadata and metadata['workspace_truck_ids']:
        try:
            ws_trucks = json.loads(metadata['workspace_truck_ids'])
            if ws_trucks is not None:
                ws_trucks_filter = [int(t) for t in ws_trucks if t is not None]
                ua_cond = (
                    db.and_(Customer.truck_id.is_(None), Customer.deployed_route_key.in_(ua_keys_filter))
                    if (metadata.get('is_from_template') == 'true' and ua_keys_filter)
                    else Customer.truck_id.is_(None)
                )
                if ws_trucks_filter:
                    query = query.filter(db.or_(ua_cond, Customer.truck_id.in_(ws_trucks_filter)))
                else:
                    query = query.filter(ua_cond)
        except Exception:
            pass

    customers_db = query.order_by(Customer.truck_id.asc(), Customer.stop_number.asc()).all()

    drivers_data = build_live_drivers_summary()
    driver_by_truck = {}
    for dd in drivers_data:
        if dd.get('truck_id') is not None and dd.get('assigned_template_id'):
            driver_by_truck[int(dd['truck_id'])] = dd

    unassigned_meta_by_key = {
        u.get('route_key'): u for u in unassigned_meta_list
        if isinstance(u, dict) and u.get('route_key')
    }

    raw_end_coords = []
    if 'end_coords' in metadata and metadata['end_coords']:
        try:
            raw_end_coords = json.loads(metadata['end_coords'])
        except Exception:
            raw_end_coords = []
    elif 'end_coord' in metadata and metadata['end_coord']:
        raw_end_coords = [metadata['end_coord']]

    customers = []
    assigned_routes_dict = {}
    unassigned_routes_dict = {}
    cust_objs_by_truck = {}
    ua_cust_objs = {}

    for r in customers_db:
        r_key = None if r.truck_id is not None else (getattr(r, 'deployed_route_key', None) or 'unassigned_default')
        customers.append({
            'id': r.id, 'name': r.name, 'phone': r.phone, 'address': r.address,
            'location_url': r.location_url, 'lat': r.lat, 'lng': r.lng,
            'status': r.status, 'truck': r.truck_id, 'stop_number': r.stop_number,
            'route_key': r_key if r_key is not None else f"truck_{r.truck_id}",
            'confirmation': r.confirmation if r.confirmation else 'NOT_CONFIRMED',
            'deliver_bag': bool(getattr(r, 'deliver_bag', False)),
            'customer_status': getattr(r, 'customer_status', 'ACTIVE') or 'ACTIVE',
            'geocode_quality': getattr(r, 'geocode_quality', 'UNKNOWN') or 'UNKNOWN',
            'coord_source': getattr(r, 'coord_source', 'UNKNOWN') or 'UNKNOWN',
            'is_manually_corrected': getattr(r, 'is_manually_corrected', False) or False
        })
        if r.truck_id is not None:
            tid_int = int(r.truck_id)
            assigned_routes_dict.setdefault(tid_int, []).append(r.id)
            cust_objs_by_truck.setdefault(tid_int, []).append(r)
        else:
            unassigned_routes_dict.setdefault(r_key, []).append(r.id)
            ua_cust_objs.setdefault(r_key, []).append(r)

    assigned_metrics_map = {}
    if metadata.get('assigned_route_metrics'):
        try:
            parsed_am = json.loads(metadata['assigned_route_metrics'])
            if isinstance(parsed_am, dict):
                assigned_metrics_map = parsed_am
        except Exception:
            assigned_metrics_map = {}

    metrics_dirty = False
    ua_metrics_dirty = False

    routes = []
    route_groups = []
    route_times = []
    route_distances = []

    sorted_assigned_tids = sorted(assigned_routes_dict.keys())
    for idx, t_id in enumerate(sorted_assigned_tids):
        routes.append(assigned_routes_dict[t_id])
        drv = driver_by_truck.get(int(t_id))
        s_coord = start_coords[min(idx, len(start_coords) - 1)] if start_coords else '23.0225, 72.5714'
        e_coord = raw_end_coords[min(idx, len(raw_end_coords) - 1)] if raw_end_coords else None
        t_stops = cust_objs_by_truck.get(int(t_id), [])

        prev_det = assigned_metrics_map.get(str(t_id))
        det = _compute_metrics_for_stops_detailed(
            t_stops, s_coord, end_coord_str=e_coord, route_key=f"truck_{t_id}"
        )
        if not isinstance(prev_det, dict) or prev_det.get('sig') != det.get('sig') or prev_det.get('status') != det.get('status') or prev_det.get('distance_m') != det.get('distance_m') or prev_det.get('duration_s') != det.get('duration_s'):
            assigned_metrics_map[str(t_id)] = det
            metrics_dirty = True

        m_status = det.get('status', 'UNAVAILABLE')
        t_dist = det.get('distance_m') if m_status == 'OK' else None
        t_time = det.get('duration_s') if m_status == 'OK' else None
        route_distances.append(int(t_dist) if t_dist is not None else 0)
        route_times.append(int(t_time) if t_time is not None else 0)
        route_groups.append({
            'route_key': f"truck_{t_id}",
            'is_assigned': True,
            'status': 'ASSIGNED',
            'truck_id': int(t_id),
            'driver_id': drv.get('id') if drv else None,
            'driver_name': drv.get('name') or drv.get('username') if drv else None,
            'template_id': drv.get('assigned_template_id') if drv else None,
            'template_name': (drv.get('assigned_template_name') if drv else None) or metadata.get('current_template_name'),
            'distance_m': int(t_dist) if t_dist is not None else None,
            'duration_s': int(t_time) if t_time is not None else None,
            'drive_duration_s': det.get('drive_duration_s'),
            'service_duration_s': det.get('service_duration_s'),
            'metrics_provider': det.get('provider'),
            'metrics_status': m_status,
            'metrics_error': det.get('error'),
            'start_coord': s_coord,
            'end_coord': e_coord or (end_coords[min(idx, len(end_coords) - 1)] if end_coords else '23.0225, 72.5714')
        })

    # Append unassigned deployed routes (ordered cleanly using Metadata ordering first)
    ordered_ua_keys = [u.get('route_key') for u in unassigned_meta_list if u.get('route_key') in unassigned_routes_dict]
    for rk in unassigned_routes_dict.keys():
        if rk not in ordered_ua_keys:
            ordered_ua_keys.append(rk)

    for rk in ordered_ua_keys:
        ua_meta = unassigned_meta_by_key.get(rk)
        if ua_meta is None:
            ua_meta = {
                'route_key': rk,
                'start_coord': start_coords[0] if start_coords else '23.0225, 72.5714',
                'end_coord': raw_end_coords[0] if raw_end_coords else None
            }
            unassigned_meta_list.append(ua_meta)
            unassigned_meta_by_key[rk] = ua_meta
            ua_metrics_dirty = True

        s_coord = ua_meta.get('start_coord') or (start_coords[0] if start_coords else '23.0225, 72.5714')
        e_coord = ua_meta.get('end_coord') or (raw_end_coords[0] if raw_end_coords else None)
        u_stops = ua_cust_objs.get(rk, [])
        det = _compute_metrics_for_stops_detailed(
            u_stops, s_coord, end_coord_str=e_coord, route_key=rk
        )
        if (
            ua_meta.get('metrics_status') != det.get('status')
            or ua_meta.get('distance_m') != det.get('distance_m')
            or ua_meta.get('duration_s') != det.get('duration_s')
            or ua_meta.get('metrics_provider') != det.get('provider')
        ):
            ua_meta['distance_m'] = det.get('distance_m')
            ua_meta['duration_s'] = det.get('duration_s')
            ua_meta['drive_duration_s'] = det.get('drive_duration_s')
            ua_meta['service_duration_s'] = det.get('service_duration_s')
            ua_meta['metrics_provider'] = det.get('provider')
            ua_meta['metrics_status'] = det.get('status')
            ua_meta['metrics_error'] = det.get('error')
            ua_metrics_dirty = True

        routes.append(unassigned_routes_dict[rk])
        m_status = det.get('status', 'UNAVAILABLE')
        ua_dist = det.get('distance_m') if m_status == 'OK' else None
        ua_time = det.get('duration_s') if m_status == 'OK' else None
        route_distances.append(int(ua_dist) if ua_dist is not None else 0)
        route_times.append(int(ua_time) if ua_time is not None else 0)
        route_groups.append({
            'route_key': rk,
            'is_assigned': False,
            'status': 'UNASSIGNED',
            'truck_id': None,
            'driver_id': None,
            'driver_name': None,
            'template_id': ua_meta.get('template_id') or metadata.get('current_template_id'),
            'template_name': ua_meta.get('template_name') or metadata.get('current_template_name') or 'Deployed Route',
            'distance_m': int(ua_dist) if ua_dist is not None else None,
            'duration_s': int(ua_time) if ua_time is not None else None,
            'drive_duration_s': det.get('drive_duration_s'),
            'service_duration_s': det.get('service_duration_s'),
            'metrics_provider': det.get('provider'),
            'metrics_status': m_status,
            'metrics_error': det.get('error'),
            'start_coord': s_coord,
            'end_coord': e_coord or (end_coords[0] if end_coords else '23.0225, 72.5714')
        })

    if metrics_dirty or ua_metrics_dirty:
        try:
            if metrics_dirty:
                am_row = Metadata.query.filter_by(key='assigned_route_metrics').first()
                if not am_row:
                    am_row = Metadata(key='assigned_route_metrics')
                    db.session.add(am_row)
                am_row.value = json.dumps(assigned_metrics_map)

                if not req_truck_id and not template_id:
                    assigned_only_times = [
                        int(g['duration_s'] or 0) if g.get('metrics_status') == 'OK' else 0
                        for g in route_groups if g.get('is_assigned')
                    ]
                    assigned_only_dists = [
                        int(g['distance_m'] or 0) if g.get('metrics_status') == 'OK' else 0
                        for g in route_groups if g.get('is_assigned')
                    ]
                    for k_m, v_m in [('route_times', json.dumps(assigned_only_times)), ('route_distances', json.dumps(assigned_only_dists))]:
                        row_m = Metadata.query.filter_by(key=k_m).first()
                        if not row_m:
                            row_m = Metadata(key=k_m)
                            db.session.add(row_m)
                        row_m.value = v_m
            if ua_metrics_dirty:
                ua_row = Metadata.query.filter_by(key='unassigned_routes').first()
                if not ua_row:
                    ua_row = Metadata(key='unassigned_routes')
                    db.session.add(ua_row)
                ua_row.value = json.dumps(unassigned_meta_list)
            db.session.commit()
        except Exception as persist_err:
            db.session.rollback()
            app.logger.warning(f"Failed to persist healed route metrics in /api/data: {persist_err}")

    ok_groups = [g for g in route_groups if g.get('metrics_status') == 'OK' and g.get('distance_m') is not None and g.get('duration_s') is not None]
    unavail_groups = [g for g in route_groups if g.get('metrics_status') == 'UNAVAILABLE']
    if not route_groups:
        summary_status = 'EMPTY'
    elif not ok_groups and unavail_groups:
        summary_status = 'UNAVAILABLE'
    elif ok_groups and unavail_groups:
        summary_status = 'PARTIAL'
    else:
        summary_status = 'OK'

    metrics_summary = {
        'status': summary_status,
        'total_distance_m': sum(int(g['distance_m']) for g in ok_groups) if ok_groups else None,
        'avg_duration_s': int(round(sum(int(g['duration_s']) for g in ok_groups) / len(ok_groups))) if ok_groups else None,
        'total_drive_duration_s': sum(int(g.get('drive_duration_s') or 0) for g in ok_groups) if ok_groups else None,
        'total_service_duration_s': sum(int(g.get('service_duration_s') or 0) for g in ok_groups) if ok_groups else None,
        'route_count': len(route_groups),
        'calculated_count': len(ok_groups),
        'unavailable_count': len(unavail_groups),
        'providers': sorted({g.get('metrics_provider') for g in route_groups if g.get('metrics_provider') and g.get('metrics_provider') != 'none'}),
        'error': next((g.get('metrics_error') for g in unavail_groups if g.get('metrics_error')), None)
    }

    driver_tokens = {}
    if 'driver_tokens' in metadata:
        driver_tokens = json.loads(metadata['driver_tokens'])

    # Calculate identical coordinate warnings for 3+ identical geocoded/default stops
    identical_coord_warnings = []
    coord_counts = {}
    for c in customers:
        if c.get('lat') is not None and c.get('lng') is not None:
            pt = (round(c['lat'], 5), round(c['lng'], 5))
            coord_counts.setdefault(pt, []).append(c)

    for pt, grp in coord_counts.items():
        if len(grp) >= 3 and any(x.get('coord_source') in ('GEOCODE', 'DEFAULT') for x in grp):
            names = [x.get('name', 'Stop') for x in grp[:3]]
            identical_coord_warnings.append({
                'lat': pt[0],
                'lng': pt[1],
                'count': len(grp),
                'names': names,
                'message': f"{len(grp)} stops share identical geocoded coordinates ({pt[0]}, {pt[1]}): {', '.join(names)}..."
            })

    active_dep = RouteDeployment.query.filter_by(status='ACTIVE').order_by(RouteDeployment.id.desc()).first()
    return jsonify({
        'customers': customers,
        'identical_coord_warnings': identical_coord_warnings,
        'routes': routes,
        'route_groups': route_groups,
        'route_times': route_times,
        'route_distances': route_distances,
        'metrics_summary': metrics_summary,
        'start_coords': start_coords,
        'end_coords': end_coords,
        'driver_tokens': driver_tokens,
        'drivers': drivers_data,
        'assigned_count': len(sorted_assigned_tids),
        'unassigned_count': len(ordered_ua_keys),
        'is_from_template': metadata.get('is_from_template') == 'true',
        'current_template_id': metadata.get('current_template_id'),
        'current_template_name': metadata.get('current_template_name'),
        'active_deployment': {
            'id': active_dep.id,
            'template_id': active_dep.template_id,
            'template_name': active_dep.template_name,
            'status': active_dep.status,
            'deployed_at': active_dep.deployed_at.isoformat() if active_dep.deployed_at else None,
        } if active_dep else None,
        'outlier_warnings': json.loads(metadata.get('outlier_warnings', '[]'))
    })


@app.route('/api/live_drivers', methods=['GET'])
def api_live_drivers():
    """Fast SQL-only endpoint returning driver profiles and truck/route assignments for Live Tracking."""
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
    if caller.role == 'ADMIN':
        if not (user_has_permission(caller, 'tracking.view_map') or
                user_has_permission(caller, 'tracking.view_trucks') or
                user_has_permission(caller, 'tracking.view_driver_progress') or
                user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: Insufficient permissions'}), 403
        return jsonify({'success': True, 'drivers': build_live_drivers_summary()})
    elif caller.role == 'DRIVER':
        d_item = {
            'id': caller.id,
            'username': caller.username,
            'name': caller.name,
            'truck_id': caller.truck_id,
            'assigned_template_id': getattr(caller, 'assigned_template_id', None),
            'assigned_template_name': None
        }
        if d_item['assigned_template_id']:
            t = db.session.get(SavedTemplate, d_item['assigned_template_id'])
            if t:
                d_item['assigned_template_name'] = t.name
        return jsonify({'success': True, 'drivers': [d_item]})
    return jsonify({'error': 'Forbidden: Access denied'}), 403

@app.route('/api/mark_completed/<int:customer_id>', methods=['POST'])
@login_required
def mark_completed(customer_id):
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
    customer = db.session.get(Customer, customer_id)
    if not customer:
        return jsonify({'error': 'Customer not found'}), 404
        
    if caller.role != 'ADMIN':
        if not caller.truck_id or customer.truck_id is None or int(caller.truck_id) != int(customer.truck_id):
            return jsonify({'error': 'Forbidden: Stop does not belong to your assigned truck'}), 403
        active_da = _get_active_in_progress_assignment(caller)
        if not active_da:
            return jsonify({'error': 'Forbidden: No active IN_PROGRESS route assigned'}), 403
    elif not getattr(caller, 'is_superadmin', False):
        if not (user_has_permission(caller, 'routes.edit') or user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: You do not have permission to mark stops completed'}), 403
            
    customer.status = 'COMPLETED'
    db.session.commit()

    # Sync to Firebase
    try:
        import requests
        firebase_url = get_firebase_rtdb_url()
        
        id_token = get_firebase_token()
        if id_token:
            requests.patch(f"{firebase_url}/routes/route_{customer.truck_id}/stops/{customer.id}.json?{get_firebase_auth_param(id_token)}", json={"status": "COMPLETED"}, timeout=5)
    except Exception as e:
        print("Firebase sync error in mark_completed:", e)
        
    return jsonify({'success': True, 'status': 'COMPLETED'})

_stale_route_wipe_ts = {}
_stale_route_wipe_lock = threading.Lock()


@app.route('/api/resolve_token')
def resolve_token():
    token = request.args.get('token')
    skip_fb_token = request.args.get('skip_fb_token') in ('1', 'true', 'yes')
    if not token:
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            token = auth_header[7:].strip()
        token = token or request.headers.get('X-Driver-Token') or request.headers.get('X-Admin-Token')
    if not token:
        return jsonify({'error': 'Missing token'}), 400
        
    try:
        driver = verify_auth_token(token)
        if not driver:
            return jsonify({'error': 'Invalid or expired token'}), 401

        if driver.role == 'ADMIN':
            fb_custom_token = None
            if not skip_fb_token:
                try:
                    fb_custom_token, _ = create_firebase_custom_token(driver)
                except Exception:
                    pass
            return jsonify({
                'is_admin': True,
                'role': 'ADMIN',
                'truck_id': '1',
                'driver_name': driver.name or driver.username,
                'driver_id': driver.id,
                'has_assigned_route': False,
                'assigned_template_id': None,
                'assigned_template_name': None,
                'stop_count': 0,
                'firebase_custom_token': fb_custom_token
            })
        if driver.role == 'DRIVER':
            # Check if this driver currently has an active IN_PROGRESS assignment or assigned template
            active_da = _get_active_in_progress_assignment(driver)
            has_assigned_route = False
            assigned_tmpl_name = None
            eff_tpl_id = (active_da.snapshot_template_id if active_da and active_da.snapshot_template_id else driver.assigned_template_id)
            if eff_tpl_id:
                tmpl = db.session.get(SavedTemplate, eff_tpl_id)
                if tmpl:
                    has_assigned_route = True
                    assigned_tmpl_name = (active_da.route_name if active_da and active_da.route_name else tmpl.name)
            
            # Verify if customers actually exist in DB for this truck
            cust_count = 0
            if driver.truck_id:
                cust_count = Customer.query.filter(Customer.truck_id == driver.truck_id, Customer.id > -1000).count()
                if cust_count == 0:
                    has_assigned_route = False
            else:
                has_assigned_route = False
                
            # If no route is assigned, wipe stale ghost stops in Firebase asynchronously (debounced, never blocks HTTP)
            if not has_assigned_route and driver.truck_id:
                tid_wipe = int(driver.truck_id)
                now_mono = time.monotonic()
                should_wipe = False
                with _stale_route_wipe_lock:
                    if (now_mono - _stale_route_wipe_ts.get(tid_wipe, 0.0)) >= 15.0:
                        _stale_route_wipe_ts[tid_wipe] = now_mono
                        should_wipe = True
                if should_wipe:
                    if app.config.get('TESTING'):
                        try:
                            id_token = get_firebase_token()
                            if id_token:
                                firebase_url = get_firebase_rtdb_url()
                                _fb_http_delete(f"{firebase_url}/routes/route_{tid_wipe}.json?{get_firebase_auth_param(id_token)}", timeout=2)
                        except Exception:
                            pass
                    else:
                        def _async_wipe(target_tid=tid_wipe):
                            try:
                                with app.app_context():
                                    id_token = get_firebase_token()
                                    if id_token:
                                        firebase_url = get_firebase_rtdb_url()
                                        _fb_http_delete(f"{firebase_url}/routes/route_{target_tid}.json?{get_firebase_auth_param(id_token)}", timeout=2)
                            except Exception:
                                pass
                        _firebase_mirror_executor.submit(_async_wipe)

            fb_custom_token = None
            if not skip_fb_token:
                try:
                    _sync_driver_assignment_best_effort(driver)
                    fb_custom_token, _ = create_firebase_custom_token(driver)
                except Exception:
                    pass

            return jsonify({
                'truck_id': str(driver.truck_id) if driver.truck_id is not None else None,
                'driver_name': driver.name or driver.username,
                'driver_id': driver.id,
                'has_assigned_route': has_assigned_route,
                'assigned_template_id': driver.assigned_template_id if has_assigned_route else None,
                'assigned_template_name': assigned_tmpl_name,
                'stop_count': cust_count,
                'firebase_custom_token': fb_custom_token
            })
        return jsonify({'error': 'Unauthorized role'}), 403
    except Exception:
        pass
        
    return jsonify({'error': 'Invalid or expired token'}), 401

def sanitize_formula_injection(val):
    """Neutralize spreadsheet formula injection characters in untrusted exported strings."""
    if isinstance(val, str) and len(val) > 0:
        stripped = val.lstrip(' \t\r\n')
        if val[0] in ('=', '+', '-', '@', '\t', '\r', '\n') or (stripped and stripped[0] in ('=', '+', '-', '@')):
            return f"'{val}"
    return val


@app.route('/download_excel')
@any_permission_required('routes.generate_view', 'routes.view', 'customers.export')
def download_excel():
    assignment_id = request.args.get('assignment_id')
    template_id = request.args.get('template_id')

    data = []
    if assignment_id or template_id:
        da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, template_id)
        if err_resp:
            return err_resp[0].get('error', 'Route not found'), err_resp[1]
        if da_target and da_target.status == 'IN_PROGRESS' and da_target.is_active_session and da_target.truck_id is not None:
            customers = Customer.query.filter_by(truck_id=int(da_target.truck_id)).order_by(Customer.stop_number.asc()).all()
            data = [{
                'truck': c.truck_id, 'stop_number': c.stop_number,
                'name': sanitize_formula_injection(c.name), 'phone': sanitize_formula_injection(c.phone),
                'address': sanitize_formula_injection(c.address), 'location_url': sanitize_formula_injection(c.location_url),
                'lat': c.lat, 'lng': c.lng, 'status': c.status
            } for c in customers]
        elif snap_target and snap_target.customers_json:
            raw_stops = sorted(
                [s for s in json.loads(snap_target.customers_json or '[]') if isinstance(s, dict)],
                key=lambda x: (x.get('stop_number') is None, x.get('stop_number') or 0)
            )
            eff_truck = da_target.truck_id if da_target else None
            data = [{
                'truck': eff_truck if eff_truck is not None else s.get('truck_id'),
                'stop_number': s.get('stop_number'),
                'name': sanitize_formula_injection(s.get('name')),
                'phone': sanitize_formula_injection(s.get('phone')),
                'address': sanitize_formula_injection(s.get('address')),
                'location_url': sanitize_formula_injection(s.get('location_url')),
                'lat': s.get('lat'), 'lng': s.get('lng'), 'status': s.get('status', 'PENDING')
            } for s in raw_stops]
        if not data:
            return "No data", 400
    else:
        customers = Customer.query.order_by(Customer.truck_id.asc(), Customer.stop_number.asc()).all()
        if not customers: return "No data", 400
        data = [{
            'truck': c.truck_id,
            'stop_number': c.stop_number,
            'name': sanitize_formula_injection(c.name),
            'phone': sanitize_formula_injection(c.phone),
            'address': sanitize_formula_injection(c.address),
            'location_url': sanitize_formula_injection(c.location_url),
            'lat': c.lat,
            'lng': c.lng,
            'status': c.status
        } for c in customers]
    
    df = pd.DataFrame(data)
    export_path = os.path.join(app.config['UPLOAD_FOLDER'], 'optimized_routes.xlsx')
    df.to_excel(export_path, index=False)
    
    return send_file(export_path, as_attachment=True)

@app.route('/api/remove_stop', methods=['POST'])
@any_permission_required('routes.edit', 'templates.remove_customer')
def remove_stop():
    data = request.get_json(silent=True) or {}
    cust_id = data.get('customer_id')
    raw_truck_id = data.get('truck_id')
    route_key_arg = data.get('route_key')

    assignment_id = data.get('assignment_id') or request.args.get('assignment_id')
    if cust_id is None:
        return jsonify({'error': 'Missing customer_id or truck_id'}), 400

    if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
        with assignment_coordination_guard():
            da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, None)
            if err_resp:
                return jsonify(err_resp[0]), err_resp[1]
            if da_target.status == 'COMPLETED':
                return jsonify({'success': False, 'error': 'Historical completed routes are immutable and cannot be modified.'}), 409
            if not (da_target.status == 'IN_PROGRESS' and da_target.is_active_session):
                if not snap_target:
                    return jsonify({'error': 'Assignment snapshot not found'}), 404
                try:
                    cid_int = int(cust_id)
                except (ValueError, TypeError):
                    return jsonify({'error': 'Invalid customer_id'}), 400
                stops_list = json.loads(snap_target.customers_json or '[]')
                kept = [s for s in stops_list if str(s.get('id')) != str(cid_int)]
                if len(kept) == len(stops_list):
                    return jsonify({'error': 'Stop not found in assigned route snapshot'}), 404
                for idx_k, s_obj in enumerate(sorted(kept, key=lambda x: (x.get('stop_number') is None, x.get('stop_number') or 0))):
                    s_obj['stop_number'] = idx_k + 1
                snap_target.customers_json = json.dumps(kept)
                db.session.commit()
                return jsonify({'success': True, 'isolated_snapshot': True})

    truck_id = None
    is_unassigned_req = (raw_truck_id is None or str(raw_truck_id).strip() in ('', 'None', 'null', 'unassigned'))
    if not is_unassigned_req:
        try:
            truck_id = int(raw_truck_id)
        except Exception:
            return jsonify({'error': 'Invalid customer_id or truck_id'}), 400
    elif not route_key_arg:
        # Must provide either truck_id or route_key unless customer itself is unassigned
        pass

    try:
        cust_id = int(cust_id)
    except Exception:
        return jsonify({'error': 'Invalid customer_id or truck_id'}), 400

    try:
        # Fetch target customer
        sql_cust = db.session.get(Customer, cust_id)
        if not sql_cust:
            return jsonify({'error': 'Customer not found in SQL database'}), 404

        if truck_id is None and sql_cust.truck_id is not None and not route_key_arg:
            return jsonify({'error': 'Missing customer_id or truck_id'}), 400

        target_seq = sql_cust.stop_number
        effective_truck = sql_cust.truck_id
        effective_route_key = getattr(sql_cust, 'deployed_route_key', None) or route_key_arg

        db.session.delete(sql_cust)

        # Shift subsequent stops in SQL
        if target_seq is not None:
            if effective_truck is not None:
                subsequent_stops = Customer.query.filter(
                    Customer.truck_id == effective_truck,
                    Customer.stop_number > target_seq
                ).all()
            elif effective_route_key:
                subsequent_stops = Customer.query.filter(
                    Customer.truck_id.is_(None),
                    Customer.deployed_route_key == effective_route_key,
                    Customer.stop_number > target_seq
                ).all()
            else:
                subsequent_stops = Customer.query.filter(
                    Customer.truck_id.is_(None),
                    Customer.stop_number > target_seq
                ).all()
            for s in subsequent_stops:
                s.stop_number -= 1

        db.session.commit()

        # Sync to Firebase only if assigned to an actual truck
        if effective_truck is not None:
            import requests
            firebase_url = get_firebase_rtdb_url()
            id_token = get_firebase_token()
            if id_token:
                route_key = f"route_{effective_truck}"

                stops_res = requests.get(f"{firebase_url}/routes/{route_key}/stops.json?{get_firebase_auth_param(id_token)}")
                stops = stops_res.json() if stops_res.status_code == 200 and isinstance(stops_res.json(), dict) and 'error' not in stops_res.json() else {}

                if str(cust_id) in stops:
                    del stops[str(cust_id)]

                    for s_id, s_info in stops.items():
                        if isinstance(s_info, dict) and target_seq is not None and s_info.get('sequence', 0) > target_seq:
                            s_info['sequence'] -= 1

                    requests.put(f"{firebase_url}/routes/{route_key}/stops.json?{get_firebase_auth_param(id_token)}", json=stops)

        recompute_route_metrics()
        return jsonify({'success': True})
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

@app.route('/api/add_stop', methods=['POST'])
@permission_required('routes.edit')
def add_stop():
    data = request.get_json(silent=True) or {}
    if not data: return jsonify({'error': 'No data provided'}), 400
    
    name = data.get('name', 'New Stop')
    phone = data.get('phone', '')
    address = data.get('address', '')
    location_url = data.get('location_url', '')
    
    lat_val, lng_val = data.get('lat'), data.get('lng')
    if lat_val is not None and lng_val is not None:
        try: lat, lng = float(lat_val), float(lng_val)
        except ValueError: lat, lng = None, None
    else: lat, lng = None, None
    
    # Auto-detect if user pasted a map link into the address input
    if not location_url and address and ('http://' in str(address) or 'https://' in str(address) or 'maps.app.goo.gl' in str(address)):
        location_url = address
        address = ''

    # 1. Direct coordinate extraction if user typed or pasted raw coordinates
    if lat is None or lng is None:
        for candidate in [location_url, address]:
            if candidate and isinstance(candidate, str):
                c_lat, c_lng = extract_lat_lng(candidate)
                if c_lat is not None and c_lng is not None and (8.0 <= c_lat <= 38.0) and (68.0 <= c_lng <= 98.0):
                    lat, lng = c_lat, c_lng
                    break

    # 2. Extract from Google Maps URL (or shortlink)
    if lat is None or lng is None:
        if location_url:
            url_match = re.search(r'(https?://[^\s]+)', str(location_url))
            if url_match:
                lat, lng = resolve_gmaps_url(url_match.group(1))
            
    if lat is None and isinstance(lng, str):
        address = lng
        lng = None
        
    geocode_quality = 'UNKNOWN'
    coord_source = 'UNKNOWN'
    if (lat is None or lng is None) and address:
        glat, glng, gqual = geocode_address_robust(str(address))
        if glat is not None and glng is not None:
            lat, lng = glat, glng
            geocode_quality = gqual
            coord_source = 'GEOCODE'
    elif lat is not None and lng is not None:
        geocode_quality = 'EXACT'
        coord_source = 'MANUAL'
        
    if lat is None or lng is None:
        return jsonify({'error': 'Could not resolve coordinates from the provided URL or Address.'}), 400
        
    try:
        assignment_id = data.get('assignment_id') or request.args.get('assignment_id')
        if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
            with assignment_coordination_guard():
                da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, None)
                if err_resp:
                    return jsonify(err_resp[0]), err_resp[1]
                if da_target.status == 'COMPLETED':
                    return jsonify({'success': False, 'error': 'Historical completed routes are immutable and cannot be modified.'}), 409
                if not (da_target.status == 'IN_PROGRESS' and da_target.is_active_session):
                    if not snap_target:
                        return jsonify({'error': 'Assignment snapshot not found'}), 404
                    stops_list = json.loads(snap_target.customers_json or '[]')
                    max_sid = max([int(s.get('id') or 0) for s in stops_list if str(s.get('id', '')).lstrip('-').isdigit()] + [0])
                    new_sid = max(max_sid + 1, 1)
                    target_seq = int(data.get('target_sequence') or len(stops_list))
                    for s in stops_list:
                        if (s.get('stop_number') or 0) > target_seq:
                            s['stop_number'] = int(s.get('stop_number') or 0) + 1
                    new_stop = {
                        'id': new_sid,
                        'name': name,
                        'phone': phone,
                        'address': address,
                        'location_url': location_url,
                        'lat': lat,
                        'lng': lng,
                        'status': 'PENDING',
                        'truck_id': da_target.truck_id,
                        'stop_number': target_seq + 1,
                        'confirmation': 'NOT_CONFIRMED',
                        'deliver_bag': False,
                        'customer_status': 'ACTIVE',
                        'geocode_quality': geocode_quality,
                        'coord_source': coord_source,
                        'is_manually_corrected': True,
                    }
                    stops_list.append(new_stop)
                    snap_target.customers_json = json.dumps(stops_list)
                    db.session.commit()
                    return jsonify({'success': True, 'customer_id': new_sid, 'customer': new_stop, 'isolated_snapshot': True})

        max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
        new_id = max_id + 1
        
        insert_mode = data.get('insert_mode', 'auto')
        target_truck_id = data.get('target_truck_id')
        target_sequence = data.get('target_sequence', 0)
        
        if insert_mode == 'manual' and target_truck_id is not None:
            # Shift SQL sequences
            subsequent_stops = Customer.query.filter(
                Customer.truck_id == target_truck_id,
                Customer.stop_number > target_sequence).all()
            for s in subsequent_stops:
                s.stop_number += 1
                
            new_cust = Customer(
                id=new_id, name=name, phone=phone, address=address,
                location_url=location_url, lat=lat, lng=lng,
                status='PENDING', truck_id=target_truck_id, stop_number=target_sequence + 1,
                confirmation='NOT_CONFIRMED', customer_status='ACTIVE',
                geocode_quality=geocode_quality, coord_source=coord_source,
                is_manually_corrected=True
            )
            db.session.add(new_cust)
            db.session.commit()
            
            # Sync to Firebase
            import requests
            firebase_url = get_firebase_rtdb_url()
            id_token = get_firebase_token()
            if id_token:
                route_key = f"route_{target_truck_id}"
                
                stops_res = requests.get(f"{firebase_url}/routes/{route_key}/stops.json?{get_firebase_auth_param(id_token)}")
                stops = stops_res.json() if stops_res.status_code == 200 and isinstance(stops_res.json(), dict) and 'error' not in stops_res.json() else {}
                
                # Shift sequence in firebase
                for s_id, s_info in stops.items():
                    if isinstance(s_info, dict) and s_info.get('sequence', 0) > target_sequence:
                        s_info['sequence'] += 1
                
                # Add new stop
                stops[str(new_id)] = {
                    "name": name,
                    "address": address,
                    "phone": phone,
                    "lat": lat,
                    "lng": lng,
                    "sequence": target_sequence + 1,
                    "status": "PENDING",
                    "confirmation": "NOT_CONFIRMED",
                    "deliver_bag": False,
                    "customer_status": "ACTIVE"
                }
                
                requests.put(f"{firebase_url}/routes/{route_key}/stops.json?{get_firebase_auth_param(id_token)}", json=stops)
                
            recompute_route_metrics()
            return jsonify({'success': True, 'customer_id': new_id})
            
        else:
            # Auto mode
            new_cust = Customer(
                id=new_id, name=name, phone=phone, address=address,
                location_url=location_url, lat=lat, lng=lng, status='PENDING',
                confirmation='NOT_CONFIRMED', customer_status='ACTIVE',
                geocode_quality=geocode_quality, coord_source=coord_source,
                is_manually_corrected=True
            )
            db.session.add(new_cust)
            db.session.commit()
            recompute_route_metrics()
            return jsonify({'success': True, 'customer_id': new_id})
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/admin/repair_database', methods=['POST'])
@admin_required
def repair_database():
    caller = get_current_user()
    if not caller or caller.role != 'ADMIN':
        return jsonify({'error': 'Forbidden: Administrator privileges required'}), 403
    if not user_has_permission(caller, 'system.database_repair'):
        return jsonify({'error': "Forbidden: You do not have permission 'system.database_repair' to perform this action"}), 403
    try:
        data = request.get_json(silent=True) or {}
        dry_run = data.get('dry_run', True)
        
        # 1. Clean up Ghost Assignments (Drivers with assigned_template_id but no truck)
        ghost_drivers = User.query.filter(User.assigned_template_id != None, User.truck_id == None).all()
        ghost_count = len(ghost_drivers)
        ghost_details = [{"driver_id": d.id, "driver_name": d.name or d.username, "template_id": d.assigned_template_id} for d in ghost_drivers]
        
        if not dry_run:
            for d in ghost_drivers:
                d.assigned_template_id = None
            
        # 2. Re-sequence Customer stops sequentially per truck to fix any gaps
        distinct_trucks = db.session.query(Customer.truck_id).distinct().all()
        fixed_sequences = 0
        fixed_details = []
        for (truck_id,) in distinct_trucks:
            if truck_id is None: continue
            customers = Customer.query.filter_by(truck_id=truck_id).order_by(Customer.stop_number.asc()).all()
            for idx, c in enumerate(customers):
                correct_seq = idx + 1
                if c.stop_number != correct_seq:
                    fixed_details.append({"customer_id": c.id, "truck_id": truck_id, "old_seq": c.stop_number, "new_seq": correct_seq})
                    if not dry_run:
                        c.stop_number = correct_seq
                    fixed_sequences += 1
                    
        # 3. Purge completely orphaned Customers (truck_id is None)
        # Note: These might be unoptimized CSV uploads! 
        orphans = Customer.query.filter_by(truck_id=None).all()
        orphan_count = len(orphans)
        orphan_details = [{"customer_id": o.id, "name": o.name, "status": o.status} for o in orphans]
        
        if not dry_run:
            for o in orphans:
                db.session.delete(o)

        # 4. Synchronize driver revisions, generations, and prune obsolete outbox entries
        drivers = User.query.filter_by(role='DRIVER').all()
        synced_drivers = []
        for d in drivers:
            if not d.generation_id:
                d.generation_id = uuid.uuid4().hex
            led = DriverLifecycleLedger.query.filter_by(generation_id=d.generation_id).first()
            if not led:
                led = DriverLifecycleLedger(
                    generation_id=d.generation_id,
                    driver_id=d.id,
                    is_active=True,
                    last_revision=d.assignment_revision or 1
                )
                if not dry_run:
                    db.session.add(led)
            max_rev = max(d.assignment_revision or 0, led.last_revision or 0 if led else 0, 1)
            if (d.assignment_revision != max_rev) or (led and led.last_revision != max_rev):
                synced_drivers.append({"driver_id": d.id, "old_user_rev": d.assignment_revision, "old_ledger_rev": led.last_revision if led else None, "new_rev": max_rev})
                if not dry_run:
                    d.assignment_revision = max_rev
                    if led:
                        led.last_revision = max_rev
                        led.is_active = True

        pruned_outbox = []
        outbox_recs = AssignmentOutbox.query.filter(AssignmentOutbox.status != 'RESOLVED').all()
        for ob in outbox_recs:
            led = DriverLifecycleLedger.query.filter_by(generation_id=ob.generation_id).first() if ob.generation_id else None
            if led and led.last_revision and ob.revision and ob.revision < led.last_revision:
                pruned_outbox.append({"driver_id": ob.driver_id, "ob_rev": ob.revision, "ledger_rev": led.last_revision})
                if not dry_run:
                    db.session.delete(ob)

        synced_count = len(synced_drivers)
        pruned_count = len(pruned_outbox)
                
        if not dry_run:
            db.session.commit()
            return jsonify({
                'success': True,
                'message': f"Database repaired: Cleared {ghost_count} ghost route assignments, fixed {fixed_sequences} stop sequences, purged {orphan_count} orphaned customers, synchronized {synced_count} driver revisions, and pruned {pruned_count} obsolete outbox records.",
                'details': { 'ghosts': ghost_details, 'sequences': fixed_details, 'orphans': orphan_details, 'synced_drivers': synced_drivers, 'pruned_outbox': pruned_outbox }
            })
        else:
            db.session.rollback() # Ensure nothing was saved
            return jsonify({
                'success': True,
                'dry_run': True,
                'message': f"Dry run complete. Would clear {ghost_count} ghost route assignments, fix {fixed_sequences} stop sequences, purge {orphan_count} orphaned customers, synchronize {synced_count} driver revisions, and prune {pruned_count} obsolete outbox records.",
                'details': { 'ghosts': ghost_details, 'sequences': fixed_details, 'orphans': orphan_details, 'synced_drivers': synced_drivers, 'pruned_outbox': pruned_outbox }
            })
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500




@app.route('/api/ai_rebalance', methods=['POST'])
@permission_required('routes.edit')
def ai_rebalance():
    import requests
    import json
    
    # 1. Fetch current GPS from Firebase
    firebase_url = get_firebase_rtdb_url()
    id_token = get_firebase_token()
    if not id_token:
        return jsonify({'error': 'Firebase auth service temporarily unavailable'}), 503
        
    trucks_res = requests.get(f"{firebase_url}/trucks.json?{get_firebase_auth_param(id_token)}")
    trucks_data = trucks_res.json() if trucks_res.status_code == 200 and trucks_res.json() else {}
    
    # 2. Get original metadata for fallback start/end coords
    metadata_rows = Metadata.query.all()
    metadata = {row.key: row.value for row in metadata_rows}
    
    if 'start_coords' in metadata:
        original_starts = json.loads(metadata['start_coords'])
    else:
        return jsonify({'error': 'No original start locations found to determine fleet size'}), 400
        
    if 'end_coords' in metadata:
        original_ends = json.loads(metadata['end_coords'])
    else:
        original_ends = []
        
    start_coords = []
    end_coords = []
    
    num_trucks = len(original_starts)
    
    # 3. Build live start coords based on Firebase GPS (if available), else fallback to original
    for i in range(num_trucks):
        truck_id_str = str(i + 1)
        if isinstance(original_starts[i], str):
            slat, slng = map(float, original_starts[i].split(','))
        elif isinstance(original_starts[i], (list, tuple)):
            slat, slng = float(original_starts[i][0]), float(original_starts[i][1])
        else:
            slat, slng = 23.0225, 72.5714
            
        lat, lng = slat, slng
        
        # Override with live GPS if available and truck is not offline
        if truck_id_str in trucks_data:
            t = trucks_data[truck_id_str]
            if t.get('currentLat') and t.get('currentLng'): # Always use their last known position
                lat = float(t['currentLat'])
                lng = float(t['currentLng'])
                
        start_coords.append((lat, lng))
        
        if original_ends and len(original_ends) > i:
            end_val = original_ends[i]
        elif original_ends:
            end_val = original_ends[0]
        else:
            end_val = (lat, lng)
            
        if isinstance(end_val, str):
            elat, elng = map(float, end_val.split(','))
        elif isinstance(end_val, (list, tuple)):
            elat, elng = float(end_val[0]), float(end_val[1])
        else:
            elat, elng = lat, lng
        end_coords.append((elat, elng))
            
    # 4. Get all PENDING stops (exclude Depot -1000)
    pending_customers = Customer.query.filter(Customer.status == 'PENDING', Customer.id > -1000).all()
    if not pending_customers:
        return jsonify({'error': 'No pending stops to rebalance'}), 400
        
    customers_data = [{
        'id': c.id, 'name': c.name, 'phone': c.phone, 'address': c.address,
        'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng
    } for c in pending_customers if not (c.confirmation == 'CANCELLED' and not getattr(c, 'deliver_bag', False))]
    
    cancelled_customers = [c for c in pending_customers if c.confirmation == 'CANCELLED' and not getattr(c, 'deliver_bag', False)]
    cancelled_by_truck = {}
    for c in cancelled_customers:
        tid = c.truck_id or 1
        if tid not in cancelled_by_truck: cancelled_by_truck[tid] = []
        cancelled_by_truck[tid].append(c)
    
    # 5. Run AI
    valid_customers_data = [c for c in customers_data if c.get('lat') is not None and c.get('lng') is not None and c.get('geocode_quality') != 'FAILED']
    aco = ACO_VRP(start_coords, end_coords, valid_customers_data, num_trucks=num_trucks)
    routes, route_times, route_distances = aco.run()
    
    active_routes = []
    active_route_times = []
    active_route_distances = []
    for r, t, d in zip(routes, route_times, route_distances):
        if len(r) > 0:
            active_routes.append(r)
            active_route_times.append(t)
            active_route_distances.append(d)
            
    # 6. Apply new routes to DB
    # First, clear truck assignments for all pending stops
    for c in pending_customers:
        c.truck_id = None
        c.stop_number = None
        
    routes_payload = {}
    
    for truck_idx, route in enumerate(active_routes):
        truck_id = truck_idx + 1
        route_key = f"route_{truck_id}"
        routes_payload[route_key] = {}
        
        for stop_num, cid in enumerate(route):
            for c in pending_customers:
                if c.id == cid:
                    c.truck_id = truck_id
                    c.stop_number = stop_num + 1
                    
                    routes_payload[route_key][str(cid)] = {
                        "name": c.name,
                        "address": c.address,
                        "phone": c.phone or '',
                        "lat": c.lat,
                        "lng": c.lng,
                        "sequence": stop_num + 1,
                        "status": "PENDING",
                        "confirmation": c.confirmation or "NOT_CONFIRMED",
                        "deliver_bag": bool(getattr(c, "deliver_bag", False)),
                        "customer_status": getattr(c, "customer_status", "ACTIVE") or "ACTIVE"
                    }
                    
        # Append cancelled customers
        if truck_id in cancelled_by_truck:
            for c in cancelled_by_truck[truck_id]:
                stop_num = len(route)
                c.truck_id = truck_id
                c.stop_number = stop_num + 1
                
                routes_payload[route_key][str(c.id)] = {
                    "name": c.name,
                    "address": c.address,
                    "phone": c.phone or '',
                    "lat": c.lat,
                    "lng": c.lng,
                    "sequence": stop_num + 1,
                    "status": c.status,
                    "confirmation": "CANCELLED",
                    "deliver_bag": bool(getattr(c, "deliver_bag", False)),
                    "customer_status": getattr(c, "customer_status", "ACTIVE") or "ACTIVE"
                }
                route.append(c.id)
                
        # Append End Location as the final stop
        if end_coords:
            end_idx = min(truck_idx, len(end_coords) - 1)
            depot_lat, depot_lng = end_coords[end_idx]
            
            # Check if depot exists
            depot_cid = -1000 - truck_idx
            depot_c = db.session.get(Customer, depot_cid)
            if not depot_c:
                depot_c = Customer(
                    id=depot_cid, name='End Location / Depot', address='Return to Depot',
                    lat=depot_lat, lng=depot_lng, status='PENDING'
                )
                db.session.add(depot_c)
                
            depot_c.truck_id = truck_id
            depot_c.stop_number = len(route) + 1
            
            routes_payload[route_key][str(depot_cid)] = {
                "name": depot_c.name,
                "address": depot_c.address,
                "phone": '',
                "lat": depot_c.lat,
                "lng": depot_c.lng,
                "sequence": len(route) + 1,
                "status": "PENDING",
                "confirmation": "NOT_CONFIRMED",
                "customer_status": "ACTIVE"
            }
            
    # Update Metadata with new times and distances
    m_times = Metadata.query.filter_by(key='route_times').first()
    if m_times: m_times.value = json.dumps(active_route_times)
    m_dist = Metadata.query.filter_by(key='route_distances').first()
    if m_dist: m_dist.value = json.dumps(active_route_distances)
    
    db.session.commit()
    
    # Add back COMPLETED stops so driver apps keep their historical progress for the day
    completed_customers = Customer.query.filter(Customer.status == 'COMPLETED').all()
    for c in completed_customers:
        if c.truck_id:
            route_key = f"route_{c.truck_id}"
            if route_key not in routes_payload: routes_payload[route_key] = {}
            routes_payload[route_key][str(c.id)] = {
                "name": c.name,
                "address": c.address,
                "phone": c.phone or '',
                "lat": c.lat,
                "lng": c.lng,
                "sequence": c.stop_number,
                "status": "COMPLETED",
                "confirmation": c.confirmation or "NOT_CONFIRMED",
                "deliver_bag": bool(getattr(c, "deliver_bag", False)),
                "customer_status": getattr(c, "customer_status", "ACTIVE") or "ACTIVE"
            }

    # 7. Push to Firebase
    requests.delete(f"{firebase_url}/routes.json?{get_firebase_auth_param(id_token)}")
    for route_key, stops in routes_payload.items():
        requests.put(f"{firebase_url}/routes/{route_key}.json?{get_firebase_auth_param(id_token)}", json={"stops": stops})
        
    recompute_route_metrics()
    return jsonify({'success': True})

@app.route('/api/update_route_manual', methods=['POST'])
@permission_required('routes.edit')
def update_route_manual():
    try:
        req_json = request.get_json(silent=True) or {}
        assignment_id = req_json.get('assignment_id') or request.args.get('assignment_id')
        data = req_json.get('routes', {})

        if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
            with assignment_coordination_guard():
                da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, None)
                if err_resp:
                    return jsonify(err_resp[0]), err_resp[1]
                if da_target.status == 'COMPLETED':
                    return jsonify({'success': False, 'error': 'Historical completed routes are immutable and cannot be modified.'}), 409
                if not (da_target.status == 'IN_PROGRESS' and da_target.is_active_session):
                    if not snap_target:
                        return jsonify({'error': 'Assignment snapshot not found'}), 404
                    stops_list = json.loads(snap_target.customers_json or '[]')
                    stop_map = {str(s.get('id')): s for s in stops_list if isinstance(s, dict)}
                    new_order = []
                    seen_ids = set()
                    for _gk, stop_ids in data.items():
                        for cid in (stop_ids or []):
                            s_obj = stop_map.get(str(cid))
                            if s_obj and str(cid) not in seen_ids:
                                seen_ids.add(str(cid))
                                s_obj['stop_number'] = len(new_order) + 1
                                new_order.append(s_obj)
                    for s_obj in stops_list:
                        if str(s_obj.get('id')) not in seen_ids:
                            s_obj['stop_number'] = len(new_order) + 1
                            new_order.append(s_obj)
                    snap_target.customers_json = json.dumps(new_order)
                    db.session.commit()
                    return jsonify({'success': True, 'isolated_snapshot': True})
        
        customers = Customer.query.all()
        cust_map = {c.id: c for c in customers}
        
        routes_payload = {}
        
        for group_key, stop_ids in data.items():
            key_str = str(group_key).strip()
            is_assigned_group = True
            truck_id_int = None
            unassigned_rkey = None
            if key_str.startswith('truck_') and key_str[6:].isdigit():
                truck_id_int = int(key_str[6:])
            elif key_str.lstrip('-').isdigit():
                truck_id_int = int(key_str)
            else:
                is_assigned_group = False
                unassigned_rkey = key_str

            if is_assigned_group:
                route_key = f"route_{truck_id_int}"
                if route_key not in routes_payload:
                    routes_payload[route_key] = {}

            # Re-sequence the valid customers based on their new index
            for idx, cid in enumerate(stop_ids):
                if cid in cust_map:
                    c = cust_map[cid]
                    if is_assigned_group:
                        c.truck_id = truck_id_int
                        c.deployed_route_key = None
                        routes_payload[route_key][str(cid)] = {
                            "name": c.name,
                            "address": c.address,
                            "phone": c.phone or '',
                            "lat": c.lat,
                            "lng": c.lng,
                            "sequence": idx + 1,
                            "status": c.status,
                            "confirmation": c.confirmation or "NOT_CONFIRMED",
                            "deliver_bag": bool(getattr(c, "deliver_bag", False)),
                            "customer_status": getattr(c, "customer_status", "ACTIVE") or "ACTIVE"
                        }
                    else:
                        c.truck_id = None
                        c.deployed_route_key = unassigned_rkey
                    c.stop_number = idx + 1

            # Preserve depot stop
            if is_assigned_group:
                depot_stops = [c for c in customers if c.truck_id == truck_id_int and (c.id <= -1000 or c.name == 'End Location / Depot')]
                for dc in depot_stops:
                    dc.stop_number = len(stop_ids) + 1
                    routes_payload[route_key][str(dc.id)] = {
                        "name": dc.name,
                        "address": dc.address,
                        "phone": '',
                        "lat": dc.lat,
                        "lng": dc.lng,
                        "sequence": dc.stop_number,
                        "status": dc.status or "PENDING",
                        "confirmation": "NOT_CONFIRMED",
                        "customer_status": "ACTIVE"
                    }
            else:
                depot_stops = [
                    c for c in customers
                    if c.truck_id is None and (getattr(c, 'deployed_route_key', None) or 'unassigned_default') == unassigned_rkey
                    and (c.id <= -1000 or c.name == 'End Location / Depot')
                ]
                for dc in depot_stops:
                    dc.stop_number = len(stop_ids) + 1

        db.session.commit()

        # Sync with Firebase (only update the assigned truck routes, never unassigned routes)
        if routes_payload:
            try:
                import requests
                firebase_url = get_firebase_rtdb_url()
                id_token = get_firebase_token()
                if id_token:
                    for route_key, stops in routes_payload.items():
                        requests.put(f"{firebase_url}/routes/{route_key}.json?{get_firebase_auth_param(id_token)}", json={"stops": stops})
            except Exception as e:
                print("Firebase sync error on manual reorder:", e)
            
        recompute_route_metrics()
        return jsonify({'success': True})
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@app.route('/api/update_customer_status', methods=['POST'])
@login_required
def update_customer_status():
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
    data = request.get_json(silent=True) or {}
    cust_id = data.get('id')
    status = data.get('customer_status')
    
    if not cust_id or not status:
        return jsonify({'error': 'Missing parameters'}), 400
        
    try:
        cust_id = int(cust_id)
    except:
        return jsonify({'error': 'Invalid customer id'}), 400
        
    c = db.session.get(Customer, cust_id)
    if not c:
        return jsonify({'error': 'Customer not found'}), 404
        
    if caller.role != 'ADMIN':
        if not caller.truck_id or c.truck_id is None or int(caller.truck_id) != int(c.truck_id):
            return jsonify({'error': 'Forbidden: Stop does not belong to your assigned truck'}), 403
    elif not getattr(caller, 'is_superadmin', False):
        if not (user_has_permission(caller, 'routes.edit') or user_has_permission(caller, 'customers.edit')):
            return jsonify({'error': 'Forbidden: You do not have permission to update customer status'}), 403
            
    try:
        c.customer_status = status
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'DB Error: {str(e)}'}), 500
        
    # Check if assigned to an active route
    if c.truck_id and c.stop_number:
        try:
            import requests
            firebase_url = get_firebase_rtdb_url()
            id_token = get_firebase_token()
            if id_token:
                payload = { "customer_status": status }
                requests.patch(f"{firebase_url}/routes/route_{c.truck_id}/stops/{c.id}.json?{get_firebase_auth_param(id_token)}", json=payload)
        except Exception as e:
            print("Firebase sync error in update_customer_status:", e)
            
    return jsonify({'success': True})


@app.route('/api/update_customer_details', methods=['POST'])
@permission_required('routes.edit')
def update_customer_details():
    data = request.get_json(silent=True) or {}
    cust_id = data.get('id')
    assignment_id = data.get('assignment_id') or request.args.get('assignment_id')
    if not cust_id:
        return jsonify({'error': 'Customer ID is required'}), 400
        
    try:
        cust_id = int(cust_id)
    except:
        return jsonify({'error': 'Invalid customer id'}), 400

    if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
        with assignment_coordination_guard():
            da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, None)
            if err_resp:
                return jsonify(err_resp[0]), err_resp[1]
            if da_target.status == 'COMPLETED':
                return jsonify({'success': False, 'error': 'Historical completed routes are immutable and cannot be modified.'}), 409
            if not (da_target.status == 'IN_PROGRESS' and da_target.is_active_session):
                if not snap_target:
                    return jsonify({'error': 'Assignment snapshot not found'}), 404
                stops_list = json.loads(snap_target.customers_json or '[]')
                tc = next((s for s in stops_list if str(s.get('id')) == str(cust_id)), None)
                if not tc:
                    return jsonify({'error': 'Customer stop not found in assigned route snapshot'}), 404
                if data.get('name'):
                    tc['name'] = str(data.get('name')).strip()
                if 'phone' in data:
                    tc['phone'] = str(data.get('phone') or '').strip()
                if 'address' in data:
                    tc['address'] = str(data.get('address') or '').strip()
                if data.get('customer_status'):
                    tc['customer_status'] = data.get('customer_status')
                if data.get('confirmation'):
                    tc['confirmation'] = data.get('confirmation')
                if 'deliver_bag' in data:
                    tc['deliver_bag'] = bool(data.get('deliver_bag'))
                if 'stop_number' in data and data.get('stop_number') is not None:
                    try:
                        tc['stop_number'] = int(data.get('stop_number'))
                    except Exception:
                        pass
                if data.get('location_url') is not None:
                    tc['location_url'] = str(data.get('location_url') or '').strip()
                if 'lat' in data and 'lng' in data and data.get('lat') is not None and data.get('lng') is not None:
                    try:
                        tc['lat'] = float(data.get('lat'))
                        tc['lng'] = float(data.get('lng'))
                        tc['is_manually_corrected'] = True
                        tc['coord_source'] = 'MANUAL'
                        tc['geocode_quality'] = 'EXACT'
                    except Exception:
                        pass
                snap_target.customers_json = json.dumps(stops_list)
                db.session.commit()
                return jsonify({'success': True, 'isolated_snapshot': True})
        
    c = db.session.get(Customer, cust_id)
    if not c:
        return jsonify({'error': 'Customer not found'}), 404
        
    name = data.get('name')
    if name:
        c.name = str(name).strip()
        
    if 'phone' in data:
        c.phone = str(data.get('phone') or '').strip()
        
    if 'address' in data:
        c.address = str(data.get('address') or '').strip()
        
    if 'customer_status' in data and data.get('customer_status'):
        c.customer_status = data.get('customer_status')
        
    if 'confirmation' in data and data.get('confirmation'):
        c.confirmation = data.get('confirmation')

    if 'deliver_bag' in data:
        c.deliver_bag = bool(data.get('deliver_bag'))

    if 'truck_id' in data:
        raw_tid = data.get('truck_id')
        if raw_tid is None or str(raw_tid).strip() in ('', 'None', 'null', 'unassigned'):
            pass  # Do not fabricate a truck assignment on unassigned stops
        else:
            try:
                c.truck_id = int(raw_tid)
                c.deployed_route_key = None
            except Exception:
                pass

    if 'stop_number' in data and data.get('stop_number') is not None:
        try:
            c.stop_number = int(data.get('stop_number'))
        except:
            pass
        
    location_url = data.get('location_url')
    if location_url is not None:
        loc_str = str(location_url).strip()
        c.location_url = loc_str
        if loc_str:
            c_lat, c_lng = extract_lat_lng(loc_str)
            if c_lat is not None and c_lng is not None and (8.0 <= c_lat <= 38.0) and (68.0 <= c_lng <= 98.0):
                c.lat, c.lng = c_lat, c_lng
            else:
                url_match = re.search(r'(https?://[^\s]+)', loc_str)
                if url_match:
                    res_lat, res_lng = resolve_gmaps_url(url_match.group(1))
                    if res_lat is not None and res_lng is not None:
                        c.lat, c.lng = res_lat, res_lng

    if 'lat' in data and 'lng' in data and data.get('lat') is not None and data.get('lng') is not None:
        try:
            c.lat = float(data.get('lat'))
            c.lng = float(data.get('lng'))
            c.is_manually_corrected = True
            c.coord_source = 'MANUAL'
            c.geocode_quality = 'EXACT'
        except:
            pass
            
    try:
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'DB Error: {str(e)}'}), 500

    # Also update matching customer in current template's JSON if currently editing a template
    curr_tmpl_meta = Metadata.query.filter_by(key='current_template_id').first()
    if curr_tmpl_meta and curr_tmpl_meta.value:
        try:
            t = db.session.get(SavedTemplate, int(curr_tmpl_meta.value))
            if t and t.customers_json:
                t_custs = json.loads(t.customers_json or '[]')
                updated_tmpl = False
                for tc in t_custs:
                    if str(tc.get('id')) == str(c.id):
                        tc['name'] = c.name
                        tc['phone'] = c.phone or ''
                        tc['address'] = c.address or ''
                        tc['location_url'] = c.location_url or ''
                        if c.lat is not None:
                            tc['lat'] = c.lat
                            tc['geocode_quality'] = 'EXACT'
                            tc['coord_source'] = 'MANUAL'
                            tc['is_manually_corrected'] = True
                        if c.lng is not None:
                            tc['lng'] = c.lng
                            tc['geocode_quality'] = 'EXACT'
                            tc['coord_source'] = 'MANUAL'
                            tc['is_manually_corrected'] = True
                        tc['customer_status'] = c.customer_status
                        tc['confirmation'] = c.confirmation
                        tc['deliver_bag'] = bool(getattr(c, 'deliver_bag', False))
                        if c.truck_id is not None:
                            tc['truck_id'] = c.truck_id
                        if c.stop_number is not None:
                            tc['stop_number'] = c.stop_number
                        updated_tmpl = True
                        break
                if updated_tmpl:
                    t.customers_json = json.dumps(t_custs)
                    db.session.commit()
        except Exception as tmpl_e:
            print("Template JSON sync error in update_customer_details:", tmpl_e)

    # Sync with Firebase if on an assigned truck
    if c.truck_id and c.stop_number:
        try:
            import requests
            firebase_url = get_firebase_rtdb_url()
            id_token = get_firebase_token()
            if id_token:
                payload = {
                    "name": c.name,
                    "phone": c.phone or "",
                    "address": c.address or "",
                    "customer_status": c.customer_status or "ACTIVE",
                    "confirmation": c.confirmation or "NOT_CONFIRMED",
                    "deliver_bag": bool(getattr(c, "deliver_bag", False)),
                    "sequence": c.stop_number
                }
                if c.lat is not None and c.lng is not None:
                    payload["lat"] = c.lat
                    payload["lng"] = c.lng
                requests.patch(f"{firebase_url}/routes/route_{c.truck_id}/stops/{c.id}.json?{get_firebase_auth_param(id_token)}", json=payload)
        except Exception as e:
            print("Firebase sync error in update_customer_details:", e)
            
    try:
        recompute_route_metrics()
    except:
        pass
        
    return jsonify({
        'success': True,
        'customer': {
            'id': c.id,
            'name': c.name,
            'phone': c.phone,
            'address': c.address,
            'location_url': c.location_url,
            'lat': c.lat,
            'lng': c.lng,
            'customer_status': c.customer_status,
            'confirmation': c.confirmation,
            'deliver_bag': bool(getattr(c, 'deliver_bag', False))
        }
    })

@app.route('/api/assign_route', methods=['POST'])
@permission_required('routes.assign_driver')
def assign_route():
    data = request.get_json(silent=True) or {}
    driver_id = data.get('driver_id')
    template_id = data.get('template_id')
    requested_truck_id = data.get('truck_id')
    
    driver = None
    if driver_id:
        try:
            driver = db.session.get(User, int(driver_id))
        except:
            driver = None
    if not driver: return jsonify({'error': 'Driver not found'}), 404
    
    if requested_truck_id:
        try:
            truck_id_int = int(requested_truck_id)
            if truck_id_int <= 0:
                return jsonify({'error': 'Invalid truck_id'}), 400
        except (ValueError, TypeError):
            return jsonify({'error': 'Invalid truck_id'}), 400

        active_da_truck_guard = _get_active_in_progress_assignment(driver)
        if driver.truck_id != truck_id_int and not (active_da_truck_guard and template_id):
            with assignment_coordination_guard():
                old_truck_id = driver.truck_id
                conflicts = _find_conflicting_active_drivers(truck_id_int, exclude_driver_id=driver.id)
                if conflicts:
                    return _truck_conflict_error_response(truck_id_int, conflicts)

                if not driver.generation_id:
                    driver.generation_id = uuid.uuid4().hex
                d_rev = allocate_next_assignment_revision()

                affected_drivers = {}
                if old_truck_id and old_truck_id != truck_id_int:
                    affected_drivers[str(driver.id)] = {
                        'old_truck': old_truck_id,
                        'target_truck': truck_id_int,
                        'action': 'GRANT',
                        'generation_id': driver.generation_id,
                        'revision': d_rev
                    }
                elif not old_truck_id:
                    affected_drivers[str(driver.id)] = {
                        'old_truck': None,
                        'target_truck': truck_id_int,
                        'action': 'GRANT',
                        'generation_id': driver.generation_id,
                        'revision': d_rev
                    }

                op_id = uuid.uuid4().hex

                # STEP 1: Durable intent persistence in SQLite BEFORE first Firebase mutation
                stage_ok, stage_err = stage_assignment_intent(op_id, 'ASSIGN_ROUTE', affected_drivers, commit=True)
                if not stage_ok:
                    return jsonify({'success': False, 'error': f"Failed to stage assignment intent: {stage_err}"}), 500

                # STEP 2: Pre-revocation in RTDB
                if old_truck_id and old_truck_id != truck_id_int:
                    old_ok, old_err = set_driver_rtdb_assignment(driver.id, None)
                    if not old_ok:
                        update_assignment_intent_status(op_id, 'FAILED', last_error=old_err)
                        return jsonify({'success': False, 'error': f"Failed to pre-revoke previous assignment for driver {driver.id}: {old_err}"}), 502

                update_assignment_intent_status(op_id, 'REVOKED', commit=False)

                # STEP 3: SQLite modification & commit
                _ensure_truck_record(truck_id_int, commit=False)
                driver.truck_id = truck_id_int
                driver.assignment_revision = d_rev
                d_led = DriverLifecycleLedger.query.filter_by(generation_id=driver.generation_id).first()
                if not d_led:
                    d_led = DriverLifecycleLedger(generation_id=driver.generation_id, driver_id=driver.id, is_active=True, last_revision=d_rev)
                    db.session.add(d_led)
                else:
                    d_led.last_revision = max(d_led.last_revision or 0, d_rev)
                    d_led.is_active = True

                upsert_driver_live_state(driver.id, truck_id=truck_id_int, status='offline', clear_coords=True, commit=False)

                update_assignment_intent_status(op_id, 'COMMITTED', commit=False)
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    if old_truck_id != truck_id_int:
                        set_driver_rtdb_assignment(driver.id, old_truck_id)
                    return jsonify({
                        'success': False,
                        'error': f'Truck {truck_id_int} is already assigned to another active driver.',
                        'conflict': True,
                        'truck_id': truck_id_int
                    }), 409
                except Exception as e:
                    db.session.rollback()
                    restore_errors = []
                    for aff_id_str, aff_info in affected_drivers.items():
                        aff_id = int(aff_id_str)
                        aff_truck = aff_info.get('old_truck')
                        r_ok, r_err = set_driver_rtdb_assignment(aff_id, aff_truck)
                        if not r_ok:
                            record_pending_rtdb_assignment(
                                aff_id, aff_truck, last_error=r_err, commit=True, op_id=op_id,
                                generation_id=aff_info.get('generation_id'), revision=aff_info.get('revision')
                            )
                            restore_errors.append(f"Driver {aff_id}: {r_err}")

                    err_msg = f"Database commit failed: {str(e)}."
                    if restore_errors:
                        err_msg += f" Firebase restoration failed for {', '.join(restore_errors)}. Outbox recovery queued."
                    else:
                        err_msg += " Pre-revoked live tracking assignments restored."
                    return jsonify({
                        'success': False,
                        'error': err_msg,
                        'pending_sync_recorded': bool(restore_errors)
                    }), 500

                # STEP 4: RTDB Grant
                grant_ok, grant_err = set_driver_rtdb_assignment(driver.id, truck_id_int)
                if not grant_ok:
                    rec_ok, rec_err = record_pending_rtdb_assignment(
                        driver.id, truck_id_int, last_error=grant_err, commit=True, op_id=op_id,
                        generation_id=driver.generation_id, revision=d_rev, action='GRANT'
                    )
                    return jsonify({
                        'success': False,
                        'error': f"Driver assignment committed to database, but Firebase RTDB sync failed: {grant_err}",
                        'pending_sync_recorded': rec_ok
                    }), 502
                else:
                    complete_assignment_intent(op_id, commit=True)

                if old_truck_id and old_truck_id != truck_id_int:
                    _clear_firebase_truck_stale_gps(old_truck_id, clear_driver_meta=True)
                if old_truck_id != truck_id_int:
                    _clear_firebase_driver_stale_gps(driver.id)
                _clear_firebase_truck_stale_gps(truck_id_int, clear_driver_meta=False)
    elif not driver.truck_id:
        return jsonify({'error': 'Driver is unassigned. Please specify a truck_id to assign a route.'}), 400
        
    try:
        import requests
        firebase_url = get_firebase_rtdb_url()
        id_token = get_firebase_token()
    except:
        id_token = None
    
    if not template_id:
        if driver.assigned_template_id:
            _safe_delete_unused_snapshot(driver.assigned_template_id)
        driver.assigned_template_id = None
        Customer.query.filter_by(truck_id=driver.truck_id).delete()
        db.session.commit()
        if id_token:
            requests.delete(f"{firebase_url}/routes/route_{driver.truck_id}.json?{get_firebase_auth_param(id_token)}")
        recompute_route_metrics()
        return jsonify({'success': True})
        
    try:
        t = db.session.get(SavedTemplate, int(template_id))
    except:
        t = None
    if not t: return jsonify({'error': 'Template not found'}), 404

    # CRITICAL: If driver already has an IN_PROGRESS route, queue this template as an upcoming
    # ASSIGNED route instead of overwriting their active route, stops, or Firebase state.
    active_da = _get_active_in_progress_assignment(driver)
    if active_da:
        import json
        t_custs = json.loads(t.customers_json or '[]')
        for idx, sc in enumerate(t_custs):
            sc['status'] = 'PENDING'
            if sc.get('stop_number') is None:
                sc['stop_number'] = idx + 1
        t_meta = json.loads(t.metadata_json or '{}')
        resp_payload, resp_code = _queue_upcoming_driver_assignment(
            driver, driver.truck_id, t.name, t_meta, t_custs, active_da, source_template_id=t.id
        )
        if resp_code == 200:
            db.session.commit()
        return jsonify(resp_payload), resp_code
    
    # Create or update dedicated assigned instance for this driver
    if driver.assigned_template_id:
        old_inst = db.session.get(SavedTemplate, driver.assigned_template_id)
        if old_inst and getattr(old_inst, 'is_assigned_instance', False):
            old_inst.name = t.name
            old_inst.metadata_json = t.metadata_json
            old_inst.customers_json = t.customers_json
            assigned_inst = old_inst
        else:
            assigned_inst = SavedTemplate(
                name=t.name,
                metadata_json=t.metadata_json,
                customers_json=t.customers_json,
                is_assigned_instance=True
            )
            db.session.add(assigned_inst)
            db.session.flush()
    else:
        assigned_inst = SavedTemplate(
            name=t.name,
            metadata_json=t.metadata_json,
            customers_json=t.customers_json,
            is_assigned_instance=True
        )
        db.session.add(assigned_inst)
        db.session.flush()

    driver.assigned_template_id = assigned_inst.id
    Customer.query.filter_by(truck_id=driver.truck_id).delete()
    db.session.flush()
    
    import json
    cust_list = json.loads(t.customers_json or '[]')
    
    existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
    valid_master_ids = set(r[0] for r in db.session.query(MasterCustomer.id).all())
    max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
    if max_id < 0:
        max_id = 0
    max_id_tracker = [max_id]

    for c in cust_list:
        raw_id = int(c['id'])
        is_depot = (raw_id <= -1000 or c.get('name') == 'End Location / Depot')
        cid = allocate_customer_id(raw_id, is_depot, driver.truck_id, existing_ids, max_id_tracker)
        raw_mid = c.get('master_customer_id')
        resolved_mid = None
        if not is_depot and raw_mid is not None and not isinstance(raw_mid, bool):
            try:
                mid_int = int(raw_mid)
                if mid_int > 0 and mid_int in valid_master_ids:
                    resolved_mid = mid_int
            except (ValueError, TypeError):
                resolved_mid = None
        new_cust = Customer(
            id=cid, name=c['name'], phone=c.get('phone'), address=c.get('address'),
            location_url=c.get('location_url'), lat=c.get('lat'), lng=c.get('lng'),
            status='PENDING', truck_id=driver.truck_id, stop_number=c.get('stop_number'),
            confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
            deliver_bag=bool(getattr(c, 'deliver_bag', False) if 'deliver_bag' not in c else c.get('deliver_bag', False)),
            customer_status=c.get('customer_status', 'ACTIVE'),
            geocode_quality=c.get('geocode_quality', 'UNKNOWN'),
            coord_source=c.get('coord_source', 'UNKNOWN'),
            is_manually_corrected=c.get('is_manually_corrected', False),
            master_customer_id=resolved_mid
        )
        db.session.add(new_cust)
        
    db.session.commit()
    
    if id_token:
        try:
            new_custs = Customer.query.filter_by(truck_id=driver.truck_id).all()
            if new_custs:
                route_key = f"route_{driver.truck_id}"
                stops_payload = {}
                for c in new_custs:
                    stops_payload[str(c.id)] = {
                        "name": c.name,
                        "address": c.address,
                        "phone": c.phone or '',
                        "lat": c.lat,
                        "lng": c.lng,
                        "sequence": c.stop_number,
                        "status": "PENDING",
                        "confirmation": c.confirmation,
                        "deliver_bag": bool(getattr(c, 'deliver_bag', False)),
                        "customer_status": getattr(c, 'customer_status', 'ACTIVE')
                    }
                requests.put(f"{firebase_url}/routes/{route_key}.json?{get_firebase_auth_param(id_token)}", json={"stops": stops_payload})
                requests.patch(f"{firebase_url}/trucks/{driver.truck_id}.json?{get_firebase_auth_param(id_token)}", json={
                    "status": "offline",
                    "routeCompleted": False,
                    "driverName": driver.name or driver.username,
                    "driverId": driver.id
                })
        except Exception as e:
            print("Firebase sync error assigning:", e)

    try:
        upsert_driver_live_state(
            driver_id=driver.id,
            truck_id=driver.truck_id,
            status='offline',
            clear_coords=True,
            commit=True
        )
    except Exception:
        pass
            
    recompute_route_metrics()
    return jsonify({'success': True})

@app.route('/api/save_template', methods=['POST'])
@any_permission_required('templates.create', 'templates.edit', 'routes.generate_save_template')
def save_template():
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    t_id = data.get('id')
    assignment_id = data.get('assignment_id') or request.args.get('assignment_id')
    is_edit_assigned = data.get('is_edit_assigned', False)
    if not name: return jsonify({'error': 'Name is required'}), 400
    
    import json

    # Route-identity isolation: when saving an upcoming/completed DriverRouteAssignment,
    # NEVER read from the shared workspace Customer table or overwrite an active driver's Firebase route.
    if assignment_id is not None or (is_edit_assigned and t_id):
        with assignment_coordination_guard():
            da_target, snap_target, err_resp = _resolve_isolated_assignment_target(assignment_id, t_id)
            if err_resp and assignment_id is not None:
                return jsonify(err_resp[0]), err_resp[1]
            if da_target:
                if da_target.status == 'COMPLETED':
                    return jsonify({'success': False, 'error': 'Historical completed routes are immutable and cannot be modified.'}), 409
                if da_target.status == 'IN_PROGRESS' and da_target.is_active_session:
                    return jsonify({
                        'success': False,
                        'error': 'Cannot overwrite an active in-progress driver route snapshot via template save.',
                        'code': 'ROUTE_ALREADY_IN_PROGRESS'
                    }), 409
                if not snap_target:
                    return jsonify({'error': 'Assigned route snapshot not found'}), 404
                incoming_custs = data.get('customers')
                if isinstance(incoming_custs, list):
                    snap_target.customers_json = json.dumps(incoming_custs)
                snap_target.name = name
                snap_target.created_at = db.func.now()
                da_target.route_name = name
                db.session.commit()
                return jsonify({'success': True, 'id': snap_target.id, 'assignment_id': da_target.id, 'isolated_snapshot': True})
            elif is_edit_assigned and not snap_target:
                return jsonify({'success': False, 'error': 'Assigned route not found'}), 404
    
    # Dump Metadata
    meta_rows = Metadata.query.all()
    meta_dict = {m.key: m.value for m in meta_rows}
    
    ws_trucks = []
    if 'workspace_truck_ids' in meta_dict and meta_dict['workspace_truck_ids']:
        try:
            ws_trucks = json.loads(meta_dict['workspace_truck_ids'])
        except:
            ws_trucks = []
            
    # Check if target is an assigned instance or master library template
    target_is_assigned = False
    t = None
    if t_id:
        try:
            t = db.session.get(SavedTemplate, int(t_id))
        except:
            t = None
        if t and getattr(t, 'is_assigned_instance', False):
            target_is_assigned = True
    if is_edit_assigned:
        target_is_assigned = True
    
    # Dump Customers (only for the target template or current workspace, never mixing other drivers' routes)
    cust_rows = None
    if target_is_assigned and t:
        drivers = User.query.filter_by(assigned_template_id=t.id).all()
        if drivers:
            truck_ids = [d.truck_id for d in drivers if d.truck_id is not None]
            if truck_ids:
                cust_rows = Customer.query.filter(Customer.truck_id.in_(truck_ids)).order_by(Customer.truck_id.asc(), Customer.stop_number.asc()).all()
    if cust_rows is None:
        if ws_trucks:
            cust_rows = Customer.query.filter(
                db.or_(Customer.truck_id.is_(None), Customer.truck_id.in_(ws_trucks))
            ).order_by(Customer.truck_id.asc(), Customer.stop_number.asc()).all()
        else:
            protected_trucks = get_active_assigned_trucks()
            if protected_trucks:
                cust_rows = Customer.query.filter(
                    db.or_(Customer.truck_id.is_(None), ~Customer.truck_id.in_(list(protected_trucks)))
                ).order_by(Customer.truck_id.asc(), Customer.stop_number.asc()).all()
            else:
                cust_rows = Customer.query.order_by(Customer.truck_id.asc(), Customer.stop_number.asc()).all()
            
    cust_list = [{
        'id': c.id, 'name': c.name, 'phone': c.phone, 'address': c.address,
        'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng,
        'status': c.status, 'truck_id': c.truck_id, 'stop_number': c.stop_number,
        'confirmation': c.confirmation if c.confirmation else 'NOT_CONFIRMED',
        'deliver_bag': bool(getattr(c, 'deliver_bag', False)),
        'customer_status': getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE',
        'geocode_quality': getattr(c, 'geocode_quality', 'UNKNOWN') or 'UNKNOWN',
        'coord_source': getattr(c, 'coord_source', 'UNKNOWN') or 'UNKNOWN',
        'is_manually_corrected': getattr(c, 'is_manually_corrected', False) or False,
        'master_customer_id': getattr(c, 'master_customer_id', None)
    } for c in cust_rows]
    
    if not t and not target_is_assigned:
        t = SavedTemplate.query.filter(
            SavedTemplate.name == name,
            (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance == None)
        ).first()
        
    if t:
        t.name = name
        t.metadata_json = json.dumps(meta_dict)
        t.customers_json = json.dumps(cust_list)
        t.created_at = db.func.now()
    else:
        t = SavedTemplate(
            name=name,
            metadata_json=json.dumps(meta_dict),
            customers_json=json.dumps(cust_list),
            is_assigned_instance=target_is_assigned
        )
        db.session.add(t)
    db.session.commit()
    
    if not target_is_assigned:
        # Update current_template_id and current_template_name in Metadata so subsequent driver assignment links to this template
        curr_id_meta = Metadata.query.filter_by(key='current_template_id').first()
        if not curr_id_meta:
            curr_id_meta = Metadata(key='current_template_id')
            db.session.add(curr_id_meta)
        curr_id_meta.value = str(t.id)
        
        curr_name_meta = Metadata.query.filter_by(key='current_template_name').first()
        if not curr_name_meta:
            curr_name_meta = Metadata(key='current_template_name')
            db.session.add(curr_name_meta)
        curr_name_meta.value = str(t.name)
        db.session.commit()
    
    # Auto-sync to drivers and Firebase ONLY if this is an assigned route instance
    if target_is_assigned:
        affected_drivers = User.query.filter_by(assigned_template_id=t.id).all()
        if affected_drivers:
            try:
                import requests
                firebase_url = get_firebase_rtdb_url()
                id_token = get_firebase_token()
            except:
                id_token = None
                
            for d in affected_drivers:
                if not d.truck_id:
                    continue
                Customer.query.filter_by(truck_id=d.truck_id).delete()
                db.session.flush()
                existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
                max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
                if max_id < 0:
                    max_id = 0
                max_id_tracker = [max_id]
                    
                for c in cust_list:
                    raw_id = int(c['id'])
                    is_depot = (raw_id <= -1000 or c.get('name') == 'End Location / Depot')
                    cid = allocate_customer_id(raw_id, is_depot, d.truck_id, existing_ids, max_id_tracker)
                    new_cust = Customer(
                        id=cid, name=c['name'], phone=c.get('phone'), address=c.get('address'),
                        location_url=c.get('location_url'), lat=c['lat'], lng=c['lng'],
                        status=c.get('status', 'PENDING'), truck_id=d.truck_id, stop_number=c.get('stop_number'),
                        confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
                        deliver_bag=bool(c.get('deliver_bag', False)),
                        customer_status=c.get('customer_status', 'ACTIVE')
                    )
                    db.session.add(new_cust)
                db.session.commit()
                
                if id_token:
                    try:
                        new_custs = Customer.query.filter_by(truck_id=d.truck_id).all()
                        if new_custs:
                            route_key = f"route_{d.truck_id}"
                            stops_payload = {}
                            for c in new_custs:
                                stops_payload[str(c.id)] = {
                                    "name": c.name,
                                    "address": c.address,
                                    "phone": c.phone or '',
                                    "lat": c.lat,
                                    "lng": c.lng,
                                    "sequence": c.stop_number,
                                    "status": c.status,
                                    "confirmation": c.confirmation,
                                    "deliver_bag": bool(getattr(c, 'deliver_bag', False)),
                                    "customer_status": getattr(c, 'customer_status', 'ACTIVE')
                                }
                            requests.put(f"{firebase_url}/routes/{route_key}.json?{get_firebase_auth_param(id_token)}", json={"stops": stops_payload})
                    except Exception as e:
                        print("Firebase sync error on template save:", e)
            recompute_route_metrics()
    
    return jsonify({'success': True})

@app.route('/api/templates', methods=['GET'])
@permission_required('templates.view')
def get_templates():
    try:
        templates = SavedTemplate.query.filter(
            (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance == None)
        ).order_by(SavedTemplate.created_at.desc()).all()
    except Exception as e:
        db.session.rollback()
        from sqlalchemy import text
        try:
            db.session.execute(text("ALTER TABLE saved_templates ADD COLUMN is_assigned_instance BOOLEAN DEFAULT FALSE;"))
            db.session.commit()
            templates = SavedTemplate.query.filter(
                (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance == None)
            ).order_by(SavedTemplate.created_at.desc()).all()
        except:
            db.session.rollback()
            try:
                templates = SavedTemplate.query.order_by(SavedTemplate.created_at.desc()).all()
            except:
                db.session.rollback()
                templates = []
    res = []
    for t in templates:
        res.append({
            'id': t.id,
            'name': t.name,
            'created_at': t.created_at.strftime('%Y-%m-%d %H:%M:%S') if t.created_at else ''
        })
    return jsonify({'success': True, 'templates': res})

@app.route('/api/assigned_routes', methods=['GET'])
@permission_required('routes.view')
def get_assigned_routes():
    # Sync latest completion statuses from Firebase
    try:
        sync_firebase_to_sql()
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        print("sync_firebase_to_sql error in get_assigned_routes:", e)

    res = []
    seen_driver_snapshots = set()
    drivers_with_assignments = set()

    # 1. Return ALL active/upcoming DriverRouteAssignment rows (supports multiple routes per driver)
    active_assignments = DriverRouteAssignment.query.filter(
        DriverRouteAssignment.status.in_(['ASSIGNED', 'IN_PROGRESS'])
    ).order_by(DriverRouteAssignment.driver_id.asc(), DriverRouteAssignment.id.asc()).all()

    for da in active_assignments:
        drv = db.session.get(User, da.driver_id)
        if not drv or not getattr(drv, 'is_active', True):
            continue
        drivers_with_assignments.add(drv.id)
        eff_truck_id = drv.truck_id if drv.truck_id is not None else da.truck_id
        snap = db.session.get(SavedTemplate, da.snapshot_template_id) if da.snapshot_template_id else None
        if snap:
            seen_driver_snapshots.add((drv.id, snap.id))

        total_stops = 0
        pending_stops = 0
        if da.is_active_session and da.status == 'IN_PROGRESS' and eff_truck_id is not None:
            stops_q = Customer.query.filter(Customer.truck_id == int(eff_truck_id), Customer.id > -1000).all()
            if not stops_q and snap and snap.customers_json:
                try:
                    t_custs = json.loads(snap.customers_json or '[]')
                except Exception:
                    t_custs = []
                if t_custs:
                    existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
                    max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
                    if max_id < 0:
                        max_id = 0
                    max_id_tracker = [max_id]
                    for c in t_custs:
                        raw_id = int(c['id'])
                        is_depot = (raw_id <= -1000 or c.get('name') == 'End Location / Depot')
                        cid = allocate_customer_id(raw_id, is_depot, int(eff_truck_id), existing_ids, max_id_tracker)
                        db.session.add(Customer(
                            id=cid, name=c.get('name', 'Stop'), phone=c.get('phone'), address=c.get('address'),
                            location_url=c.get('location_url'), lat=c.get('lat'), lng=c.get('lng'),
                            status=c.get('status', 'PENDING'), truck_id=int(eff_truck_id), stop_number=c.get('stop_number'),
                            confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
                            deliver_bag=bool(c.get('deliver_bag', False)),
                            customer_status=c.get('customer_status', 'ACTIVE')
                        ))
                    db.session.commit()
                    stops_q = Customer.query.filter(Customer.truck_id == int(eff_truck_id), Customer.id > -1000).all()
            total_stops = len(stops_q)
            pending_stops = len([c for c in stops_q if _is_actionable_pending_stop(c)])
            if total_stops > 0 and pending_stops == 0:
                da.status = 'COMPLETED'
                da.is_active_session = False
                if not da.completed_at:
                    da.completed_at = datetime.datetime.now(datetime.timezone.utc)
                if drv.assigned_template_id == da.snapshot_template_id:
                    drv.assigned_template_id = None
                continue
        elif snap and snap.customers_json:
            try:
                t_custs = [
                    c for c in json.loads(snap.customers_json or '[]')
                    if int(c.get('id') or 0) > -1000 and c.get('name') != 'End Location / Depot'
                ]
            except Exception:
                t_custs = []
            total_stops = len(t_custs)
            pending_stops = len([
                c for c in t_custs
                if (c.get('status') or 'PENDING').upper() == 'PENDING'
                and not ((c.get('confirmation') or '').upper() == 'CANCELLED' and not bool(c.get('deliver_bag', False)))
            ])

        res.append({
            'id': snap.id if snap else da.id,
            'assignment_id': da.id,
            'name': da.route_name or (snap.name if snap else f"{da.day_label} Route"),
            'day_label': da.day_label,
            'status': da.status,
            'is_active_session': bool(da.is_active_session),
            'stops_count': total_stops,
            'pending_stops_count': pending_stops,
            'driver_id': drv.id,
            'driver_name': drv.name or drv.username,
            'truck_id': eff_truck_id,
            'truck_ids': [eff_truck_id] if eff_truck_id is not None else []
        })

    # 2. Legacy fallback for drivers with User.assigned_template_id but no DriverRouteAssignment record
    try:
        legacy_drivers = User.query.filter(User.assigned_template_id != None, User.truck_id != None).all()
    except Exception:
        db.session.rollback()
        legacy_drivers = User.query.filter(User.assigned_template_id != None, User.truck_id != None).all()

    for d in legacy_drivers:
        if (d.id, d.assigned_template_id) in seen_driver_snapshots:
            continue
        t = db.session.get(SavedTemplate, d.assigned_template_id)
        if not t:
            d.assigned_template_id = None
            continue
        stops_q = Customer.query.filter(Customer.truck_id == d.truck_id, Customer.id > -1000).all()
        total_stops = len(stops_q)
        pending_stops = len([c for c in stops_q if _is_actionable_pending_stop(c)])
        if total_stops > 0 and pending_stops == 0:
            _safe_delete_unused_snapshot(t.id)
            d.assigned_template_id = None
            continue
        res.append({
            'id': t.id,
            'assignment_id': None,
            'name': t.name,
            'day_label': _extract_day_label(t.name),
            'status': 'IN_PROGRESS',
            'is_active_session': True,
            'stops_count': total_stops,
            'pending_stops_count': pending_stops,
            'driver_id': d.id,
            'driver_name': d.name or d.username,
            'truck_id': d.truck_id,
            'truck_ids': [d.truck_id]
        })

    db.session.commit()
    return jsonify({'success': True, 'assigned_routes': res})

@app.route('/api/unassign_route', methods=['POST'])
@permission_required('routes.delete')
def unassign_route():
    import json
    data = request.get_json(silent=True) or {}
    template_id = data.get('template_id')
    truck_id = data.get('truck_id')
    route_key = data.get('route_key')
    assignment_id = data.get('assignment_id')

    if assignment_id is not None and str(assignment_id).strip() not in ('', 'null', 'None'):
        try:
            da = db.session.get(DriverRouteAssignment, int(assignment_id))
        except (ValueError, TypeError):
            da = None
        if not da:
            return jsonify({'success': False, 'error': 'Assignment not found'}), 404
        drv = db.session.get(User, da.driver_id)
        snap_id = da.snapshot_template_id
        was_active = bool(da.is_active_session and da.status == 'IN_PROGRESS')
        eff_tid = (drv.truck_id if drv and drv.truck_id is not None else da.truck_id)
        db.session.delete(da)
        db.session.flush()
        if drv and drv.assigned_template_id == snap_id:
            drv.assigned_template_id = None
        if snap_id:
            still_ref = DriverRouteAssignment.query.filter_by(snapshot_template_id=snap_id).first()
            snap_obj = db.session.get(SavedTemplate, snap_id)
            if not still_ref and snap_obj and getattr(snap_obj, 'is_assigned_instance', False):
                db.session.delete(snap_obj)
        if was_active and eff_tid is not None:
            Customer.query.filter_by(truck_id=int(eff_tid)).delete(synchronize_session=False)
            drv_live = db.session.get(DriverLiveState, drv.id) if drv else None
            if drv_live:
                drv_live.active_route_session_id = None
        db.session.commit()
        if was_active and eff_tid is not None:
            try:
                import requests
                id_token = get_firebase_token()
                if id_token:
                    firebase_url = get_firebase_rtdb_url()
                    requests.delete(f"{firebase_url}/routes/route_{int(eff_tid)}.json?{get_firebase_auth_param(id_token)}", timeout=4)
            except Exception as fb_err:
                app.logger.debug(f"Unassign assignment Firebase note: {fb_err}")
        recompute_route_metrics()
        return jsonify({'success': True})
    template_id = data.get('template_id')
    truck_id = data.get('truck_id')
    route_key = data.get('route_key')

    if route_key:
        Customer.query.filter(Customer.truck_id.is_(None), Customer.deployed_route_key == str(route_key)).delete(synchronize_session=False)
        ua_row = Metadata.query.filter_by(key='unassigned_routes').first()
        if ua_row and ua_row.value:
            try:
                ua_list = json.loads(ua_row.value)
                ua_row.value = json.dumps([u for u in ua_list if u.get('route_key') != route_key])
            except Exception:
                pass
        db.session.commit()
        recompute_route_metrics()
        return jsonify({'success': True})
    
    drivers = []
    if truck_id:
        try: drivers = User.query.filter_by(truck_id=int(truck_id)).all()
        except: pass
    if not drivers and template_id:
        try: drivers = User.query.filter_by(assigned_template_id=int(template_id)).all()
        except: pass
        
    for d in drivers:
        if d.assigned_template_id:
            _safe_delete_unused_snapshot(d.assigned_template_id)
        d.assigned_template_id = None
        if d.truck_id:
            Customer.query.filter_by(truck_id=d.truck_id).delete()
            
    # Also explicitly clear Customer records for truck_id if provided directly
    if truck_id:
        try:
            Customer.query.filter_by(truck_id=int(truck_id)).delete()
        except:
            pass
            
    db.session.commit()
    
    try:
        import requests
        firebase_url = get_firebase_rtdb_url()
        id_token = get_firebase_token()
        if id_token:
            trucks_to_clear = set()
            if truck_id:
                try: trucks_to_clear.add(int(truck_id))
                except: pass
            for d in drivers:
                if d.truck_id:
                    trucks_to_clear.add(d.truck_id)
            for tid in trucks_to_clear:
                requests.delete(f"{firebase_url}/routes/route_{tid}.json?{get_firebase_auth_param(id_token)}")
                requests.patch(f"{firebase_url}/trucks/{tid}.json?{get_firebase_auth_param(id_token)}", json={
                    "driverName": None,
                    "driverId": None,
                    "status": "offline",
                    "routeCompleted": False
                })
    except Exception as e:
        print("Firebase unassign error:", e)
        
    recompute_route_metrics()
    return jsonify({'success': True})

def _get_active_in_progress_assignment(driver):
    """Return driver's genuinely active IN_PROGRESS DriverRouteAssignment, or None if orphaned."""
    if not driver:
        return None
    active_da = DriverRouteAssignment.query.filter_by(
        driver_id=driver.id,
        status='IN_PROGRESS',
        is_active_session=True
    ).first()
    if not active_da:
        return None
    eff_tid = driver.truck_id if driver.truck_id is not None else active_da.truck_id
    if eff_tid is not None:
        has_live_stops = Customer.query.filter(Customer.truck_id == int(eff_tid), Customer.id > -1000).count() > 0
        if has_live_stops:
            return active_da
    if driver.assigned_template_id and driver.assigned_template_id == active_da.snapshot_template_id:
        return active_da
    return None


def _queue_upcoming_driver_assignment(driver, truck_id, route_name, meta_dict, cust_list, active_da, source_template_id=None):
    """Store a newly assigned route as an independent ASSIGNED upcoming route without touching an IN_PROGRESS route."""
    day_lbl = _extract_day_label(route_name)
    if active_da and (active_da.day_label or '').strip().lower() == day_lbl.strip().lower():
        return {
            'success': False,
            'code': 'ROUTE_ALREADY_IN_PROGRESS',
            'error': f'{driver.name or driver.username} already has {day_lbl} IN PROGRESS'
        }, 409

    existing_upcoming = DriverRouteAssignment.query.filter(
        DriverRouteAssignment.driver_id == driver.id,
        db.func.lower(DriverRouteAssignment.day_label) == day_lbl.lower(),
        DriverRouteAssignment.status == 'ASSIGNED'
    ).first()

    if existing_upcoming and existing_upcoming.snapshot_template_id:
        snap = db.session.get(SavedTemplate, existing_upcoming.snapshot_template_id)
        if snap and getattr(snap, 'is_assigned_instance', False):
            snap.name = route_name
            snap.metadata_json = json.dumps(meta_dict or {})
            snap.customers_json = json.dumps(cust_list or [])
        else:
            snap = SavedTemplate(
                name=route_name,
                metadata_json=json.dumps(meta_dict or {}),
                customers_json=json.dumps(cust_list or []),
                is_assigned_instance=True
            )
            db.session.add(snap)
            db.session.flush()
        existing_upcoming.truck_id = truck_id
        existing_upcoming.source_template_id = source_template_id
        existing_upcoming.snapshot_template_id = snap.id
        existing_upcoming.route_name = route_name
        da_out = existing_upcoming
    else:
        snap = SavedTemplate(
            name=route_name,
            metadata_json=json.dumps(meta_dict or {}),
            customers_json=json.dumps(cust_list or []),
            is_assigned_instance=True
        )
        db.session.add(snap)
        db.session.flush()
        now_dt = datetime.datetime.now(datetime.timezone.utc)
        da_out = DriverRouteAssignment(
            driver_id=driver.id,
            truck_id=truck_id,
            day_label=day_lbl,
            source_template_id=source_template_id,
            snapshot_template_id=snap.id,
            route_name=route_name,
            status='ASSIGNED',
            route_date=now_dt.strftime('%Y-%m-%d'),
            is_active_session=False
        )
        db.session.add(da_out)
        db.session.flush()

    return {
        'success': True,
        'queued_upcoming': True,
        'active_route_preserved': True,
        'active_assignment_id': active_da.id if active_da else None,
        'assignment': da_out.to_dict(),
        'truck_id': truck_id,
        'driver_id': driver.id
    }, 200


def _extract_day_label(route_name, explicit_day=None):
    """Extract canonical weekday label from explicit input or template name."""
    weekdays = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
    raw = str(explicit_day or '').strip()
    if raw:
        for d in weekdays:
            if d.lower() == raw.lower() or d.lower() in raw.lower():
                return d
        return raw[:40]
    rn = str(route_name or '').strip()
    for d in weekdays:
        if d.lower() in rn.lower():
            return d
    return (rn[:40] if rn else 'Route')


def _safe_delete_unused_snapshot(snap_id):
    """Delete an assigned SavedTemplate snapshot ONLY if no DriverRouteAssignment references it."""
    if not snap_id:
        return
    try:
        snap_obj = db.session.get(SavedTemplate, int(snap_id))
    except Exception:
        return
    if not snap_obj or not getattr(snap_obj, 'is_assigned_instance', False):
        return
    still_referenced = DriverRouteAssignment.query.filter_by(snapshot_template_id=snap_obj.id).first()
    if not still_referenced:
        db.session.delete(snap_obj)


def _finalize_completed_driver_route(driver_obj, eff_truck_id, now_ms=None, req_jti=None, clear_active_pointer=False):
    """
    Idempotently finalize an active driver route when no actionable pending stops remain:
    - Marks active DriverRouteAssignment COMPLETED and preserves snapshot & stop history.
    - Marks DriverLiveState offline with clear_coords=True and records completed session lock.
    - Mirrors offline + routeCompleted=True to Firebase RTDB.
    Returns (was_finalized_now, finished_session_id).
    """
    ref_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    if not driver_obj:
        return False, None

    active_da = DriverRouteAssignment.query.filter_by(
        driver_id=driver_obj.id, is_active_session=True
    ).first()
    finished_session_id = active_da.route_session_id if active_da else None

    if active_da:
        active_da.status = 'COMPLETED'
        active_da.is_active_session = False
        if not active_da.completed_at:
            active_da.completed_at = now_utc
        if active_da.snapshot_template_id and eff_truck_id is not None:
            snap = db.session.get(SavedTemplate, active_da.snapshot_template_id)
            if snap:
                existing_meta_by_id = {}
                try:
                    for old_sc in json.loads(snap.customers_json or '[]'):
                        if isinstance(old_sc, dict) and old_sc.get('id') is not None:
                            existing_meta_by_id[str(old_sc.get('id'))] = old_sc
                except Exception:
                    existing_meta_by_id = {}
                latest_stops = Customer.query.filter_by(truck_id=int(eff_truck_id)).order_by(Customer.stop_number.asc()).all()
                if latest_stops:
                    now_iso = now_utc.isoformat()
                    merged_stops = []
                    for c in latest_stops:
                        prev_sc = existing_meta_by_id.get(str(c.id), {})
                        c_status = (c.status or 'PENDING').upper()
                        c_conf = c.confirmation if c.confirmation else 'NOT_CONFIRMED'
                        comp_ts = prev_sc.get('completed_at')
                        if not comp_ts and (c_status in ('COMPLETED', 'SKIPPED') or (c_conf or '').upper() in ('CANCELLED', 'CANCELED')):
                            comp_ts = now_iso
                        merged_stops.append({
                            'id': c.id, 'name': c.name, 'phone': c.phone, 'address': c.address,
                            'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng,
                            'status': c_status, 'truck_id': int(eff_truck_id), 'stop_number': c.stop_number,
                            'confirmation': c_conf,
                            'deliver_bag': bool(getattr(c, 'deliver_bag', False)),
                            'customer_status': getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE',
                            'master_customer_id': getattr(c, 'master_customer_id', None),
                            'completed_at': comp_ts,
                            'remarks': prev_sc.get('remarks') or prev_sc.get('reason') or None,
                        })
                    snap.customers_json = json.dumps(merged_stops)

    # Keep User.assigned_template_id intact on mark_stop_status so /driver reload still shows Shift Complete & history,
    # unless explicitly cleared (e.g. driver_finish_route or starting the next day's route).
    if clear_active_pointer:
        driver_obj.assigned_template_id = None

    state = db.session.get(DriverLiveState, driver_obj.id)
    if not finished_session_id and state:
        finished_session_id = state.active_route_session_id
    state = upsert_driver_live_state(
        driver_id=driver_obj.id,
        truck_id=eff_truck_id,
        status='offline',
        location_available=False,
        heartbeat_at=ref_ms,
        clear_coords=True,
        commit=False
    )
    state.active_session_id = None
    state.active_route_session_id = None
    state.logged_out_at = ref_ms
    state.route_completed_at = ref_ms
    if finished_session_id:
        state.completed_route_session_id = finished_session_id
    if req_jti:
        state.completed_token_jti = req_jti
    db.session.commit()

    if eff_truck_id is not None and not (app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False)):
        try:
            id_token = get_firebase_token()
            if id_token:
                firebase_url = get_firebase_rtdb_url()
                auth_q = get_firebase_auth_param(id_token)
                fb_off = {
                    "status": "offline",
                    "routeCompleted": True,
                    "locationAvailable": False,
                    "lastUpdated": ref_ms,
                    "heartbeatAt": ref_ms,
                    "currentLat": None,
                    "currentLng": None,
                    "lat": None,
                    "lng": None,
                    "speed": None,
                    "heading": None
                }
                _fb_http_patch(f"{firebase_url}/trucks/{int(eff_truck_id)}.json?{auth_q}", fb_off, timeout=3)
                _fb_http_patch(f"{firebase_url}/driver_locations/{int(driver_obj.id)}.json?{auth_q}", fb_off, timeout=3)
        except Exception as fb_err:
            app.logger.debug(f"Auto-offline Firebase mirror note: {fb_err}")

    return True, finished_session_id


@app.route('/api/admin/driver_assignments', methods=['GET'])
@permission_required('routes.view')
def list_admin_driver_assignments():
    driver_id_arg = request.args.get('driver_id', type=int)
    q = DriverRouteAssignment.query
    if driver_id_arg:
        q = q.filter(DriverRouteAssignment.driver_id == driver_id_arg)
    rows = q.order_by(DriverRouteAssignment.id.desc()).all()
    return jsonify({'success': True, 'assignments': [r.to_dict() for r in rows]})


@app.route('/api/admin/driver_assignments', methods=['POST'])
@permission_required('routes.assign_driver')
def create_admin_driver_assignment():
    data = request.get_json(silent=True) or {}
    driver_id = data.get('driver_id')
    template_id = data.get('template_id')
    explicit_day = data.get('day_label')
    replace_existing = bool(data.get('replace', False))

    if not driver_id or not template_id:
        return jsonify({'success': False, 'error': 'driver_id and template_id are required'}), 400

    try:
        driver = db.session.get(User, int(driver_id))
        tpl = db.session.get(SavedTemplate, int(template_id))
    except (ValueError, TypeError):
        return jsonify({'success': False, 'error': 'Invalid driver_id or template_id'}), 400

    if not driver or (driver.role or '').upper() != 'DRIVER' or not getattr(driver, 'is_active', True):
        return jsonify({'success': False, 'error': 'Active driver not found'}), 404
    if not tpl or getattr(tpl, 'is_assigned_instance', False):
        return jsonify({'success': False, 'error': 'Saved template not found'}), 404

    day_label = _extract_day_label(tpl.name, explicit_day=explicit_day)

    with assignment_coordination_guard():
        if db.engine.dialect.name == 'sqlite':
            import time as _time_asg
            from sqlalchemy import text as _sa_text_asg
            for _attempt in range(8):
                try:
                    db.session.commit()
                    db.session.execute(_sa_text_asg("BEGIN IMMEDIATE"))
                    driver = db.session.get(User, int(driver_id))
                    tpl = db.session.get(SavedTemplate, int(template_id))
                    break
                except Exception as _lock_err:
                    db.session.rollback()
                    if 'locked' in str(_lock_err).lower() and _attempt < 7:
                        _time_asg.sleep(0.05 * (_attempt + 1))
                        continue
                    raise

        existing = DriverRouteAssignment.query.filter(
            DriverRouteAssignment.driver_id == driver.id,
            db.func.lower(DriverRouteAssignment.day_label) == day_label.lower(),
            DriverRouteAssignment.status.in_(['ASSIGNED', 'IN_PROGRESS'])
        ).first()
        if existing:
            if existing.status == 'IN_PROGRESS':
                return jsonify({'success': False, 'error': f'{driver.name or driver.username} already has {day_label} IN PROGRESS'}), 409
            if not replace_existing:
                return jsonify({'success': False, 'error': f'{day_label} is already assigned to {driver.name or driver.username}', 'duplicate': True}), 409

        snap_meta = json.loads(tpl.metadata_json or '{}')
        snap_custs = json.loads(tpl.customers_json or '[]')
        for idx, sc in enumerate(snap_custs):
            sc['status'] = 'PENDING'
            if sc.get('stop_number') is None:
                sc['stop_number'] = idx + 1

        if existing and replace_existing and existing.snapshot_template_id:
            snap = db.session.get(SavedTemplate, existing.snapshot_template_id)
            if snap and getattr(snap, 'is_assigned_instance', False):
                snap.name = tpl.name
                snap.metadata_json = json.dumps(snap_meta)
                snap.customers_json = json.dumps(snap_custs)
            else:
                snap = SavedTemplate(
                    name=tpl.name,
                    metadata_json=json.dumps(snap_meta),
                    customers_json=json.dumps(snap_custs),
                    is_assigned_instance=True
                )
                db.session.add(snap)
                db.session.flush()
            existing.source_template_id = tpl.id
            existing.snapshot_template_id = snap.id
            existing.route_name = tpl.name
            existing.truck_id = driver.truck_id
            db.session.commit()
            return jsonify({'success': True, 'assignment': existing.to_dict()}), 200

        snap = SavedTemplate(
            name=tpl.name,
            metadata_json=json.dumps(snap_meta),
            customers_json=json.dumps(snap_custs),
            is_assigned_instance=True
        )
        db.session.add(snap)
        db.session.flush()

        da = DriverRouteAssignment(
            driver_id=driver.id,
            truck_id=driver.truck_id,
            day_label=day_label,
            source_template_id=tpl.id,
            snapshot_template_id=snap.id,
            route_name=tpl.name,
            status='ASSIGNED',
            route_date=(str(data.get('route_date') or '').strip()[:20] or datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')),
            is_active_session=False
        )
        db.session.add(da)
        db.session.commit()
        return jsonify({'success': True, 'assignment': da.to_dict()}), 201


@app.route('/api/admin/driver_assignments/<int:assign_id>', methods=['DELETE'])
@permission_required('routes.assign_driver')
def delete_admin_driver_assignment(assign_id):
    with assignment_coordination_guard():
        da = db.session.get(DriverRouteAssignment, assign_id)
        if not da:
            return jsonify({'success': False, 'error': 'Assignment not found'}), 404
        if da.status in ('IN_PROGRESS', 'COMPLETED') or da.is_active_session:
            return jsonify({'success': False, 'error': f'Cannot delete assignment with status {da.status}'}), 409
        db.session.delete(da)
        db.session.commit()
        return jsonify({'success': True})


@app.route('/api/driver/routes', methods=['GET'])
def api_driver_routes():
    auth_header = request.headers.get('Authorization', '')
    token = auth_header[7:].strip() if auth_header.startswith('Bearer ') else None
    token = token or request.headers.get('X-Driver-Token')
    caller = verify_auth_token(token) if token else (db.session.get(User, session.get('user_id')) if session.get('user_id') else None)
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver credentials required'}), 401

    target_driver_id = caller.id
    if (caller.role or '').upper() == 'ADMIN' and request.args.get('driver_id'):
        try:
            target_driver_id = int(request.args.get('driver_id'))
        except (ValueError, TypeError):
            pass

    q = DriverRouteAssignment.query.filter_by(driver_id=target_driver_id)
    # Drivers only see currently actionable assignments (ASSIGNED / IN_PROGRESS), never COMPLETED history
    if (caller.role or '').upper() != 'ADMIN' or not request.args.get('include_completed'):
        q = q.filter(DriverRouteAssignment.status.in_(['ASSIGNED', 'IN_PROGRESS']))
    rows = q.order_by(DriverRouteAssignment.id.asc()).all()
    assigned_list = [r.to_dict() for r in rows]
    active_row = next((r for r in rows if r.is_active_session and r.status == 'IN_PROGRESS'), None)
    return jsonify({
        'success': True,
        'driver_id': target_driver_id,
        'assignments': assigned_list,
        'schedule': assigned_list,
        'active_assignment_id': active_row.id if active_row else None,
        'active_route_session_id': active_row.route_session_id if active_row else None
    })


@app.route('/api/driver/routes/<int:assign_id>', methods=['GET'])
def api_driver_route_detail(assign_id):
    auth_header = request.headers.get('Authorization', '')
    token = auth_header[7:].strip() if auth_header.startswith('Bearer ') else None
    token = token or request.headers.get('X-Driver-Token')
    caller = verify_auth_token(token) if token else (db.session.get(User, session.get('user_id')) if session.get('user_id') else None)
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver credentials required'}), 401

    da = db.session.get(DriverRouteAssignment, assign_id)
    if not da:
        return jsonify({'success': False, 'error': 'This route has not been assigned to you yet. Please contact your administrator.'}), 404
    if (caller.role or '').upper() != 'ADMIN' and da.driver_id != caller.id:
        return jsonify({'success': False, 'error': 'Forbidden: You cannot access another driver\'s route assignment'}), 403
    if (caller.role or '').upper() != 'ADMIN' and da.status == 'COMPLETED':
        return jsonify({'success': False, 'error': 'This route has already been completed and is no longer active.'}), 404

    stops = []
    meta = {}
    if da.is_active_session and (da.truck_id or caller.truck_id):
        eff_tid = da.truck_id or caller.truck_id
        custs = Customer.query.filter_by(truck_id=int(eff_tid)).order_by(Customer.stop_number.asc()).all()
        stops = [{
            'id': c.id, 'name': c.name, 'phone': c.phone, 'address': c.address,
            'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng,
            'status': c.status, 'truck_id': c.truck_id, 'stop_number': c.stop_number,
            'confirmation': c.confirmation or 'NOT_CONFIRMED',
            'deliver_bag': bool(getattr(c, 'deliver_bag', False)),
            'customer_status': getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE'
        } for c in custs]
    elif da.snapshot_template_id:
        snap = db.session.get(SavedTemplate, da.snapshot_template_id)
        if snap:
            try:
                stops = json.loads(snap.customers_json or '[]')
            except Exception:
                stops = []
            try:
                meta = json.loads(snap.metadata_json or '{}')
            except Exception:
                meta = {}

    return jsonify({'success': True, 'assignment': da.to_dict(), 'customers': stops, 'metadata': meta})


def _build_history_summary_item(da, driver_user=None):
    """Build enriched read-only historical route summary from DriverRouteAssignment + SavedTemplate snapshot."""
    d = da.to_dict()
    if driver_user:
        d['driver_name'] = driver_user.name or driver_user.username
        d['driver_username'] = driver_user.username
    completed_cnt = 0
    skipped_cnt = 0
    cancelled_cnt = 0
    total_stops = 0
    if da.snapshot_template_id:
        snap = db.session.get(SavedTemplate, da.snapshot_template_id)
        if snap and snap.customers_json:
            try:
                stops = json.loads(snap.customers_json)
                for s in stops:
                    if not isinstance(s, dict):
                        continue
                    sid = int(s.get('id') or 0)
                    if sid <= -1000 or (s.get('name') or '').strip() == 'End Location / Depot':
                        continue
                    total_stops += 1
                    st = (s.get('status') or 'PENDING').strip().upper()
                    conf = (s.get('confirmation') or 'NOT_CONFIRMED').strip().upper()
                    if st == 'COMPLETED':
                        completed_cnt += 1
                    elif st == 'SKIPPED':
                        skipped_cnt += 1
                    elif conf in ('CANCELLED', 'CANCELED'):
                        cancelled_cnt += 1
            except Exception:
                pass
    d['total_stops'] = total_stops
    d['completed_stops'] = completed_cnt
    d['skipped_stops'] = skipped_cnt
    d['cancelled_stops'] = cancelled_cnt
    return d


@app.route('/api/admin/route_history', methods=['GET'])
@permission_required('routes.view')
def api_admin_list_route_history():
    """List completed route histories across all drivers with search and date/truck filters."""
    driver_q = (request.args.get('driver') or '').strip().lower()
    route_q = (request.args.get('route_name') or '').strip().lower()
    truck_arg = (request.args.get('truck_id') or '').strip()
    route_date_arg = (request.args.get('route_date') or '').strip()
    comp_date_arg = (request.args.get('completion_date') or '').strip()

    rows = DriverRouteAssignment.query.filter(
        DriverRouteAssignment.status == 'COMPLETED'
    ).order_by(DriverRouteAssignment.completed_at.desc(), DriverRouteAssignment.id.desc()).all()

    driver_ids = list({r.driver_id for r in rows if r.driver_id})
    users_by_id = {u.id: u for u in User.query.filter(User.id.in_(driver_ids)).all()} if driver_ids else {}

    filtered = []
    for r in rows:
        u = users_by_id.get(r.driver_id)
        item = _build_history_summary_item(r, driver_user=u)
        if driver_q:
            hay = f"{item.get('driver_name', '')} {item.get('driver_username', '')}".lower()
            if driver_q not in hay:
                continue
        if route_q and route_q not in (item.get('route_name') or '').lower():
            continue
        if truck_arg and str(item.get('truck_id') or '') != str(truck_arg):
            continue
        if route_date_arg and (item.get('route_date') or '') != route_date_arg:
            continue
        if comp_date_arg and (item.get('completion_date') or '') != comp_date_arg:
            continue
        filtered.append(item)

    return jsonify({'success': True, 'history': filtered, 'total': len(filtered)})


@app.route('/api/admin/route_history/<int:assign_id>', methods=['GET'])
@permission_required('routes.view')
def api_admin_route_history_detail(assign_id):
    da = db.session.get(DriverRouteAssignment, assign_id)
    if not da or da.status != 'COMPLETED':
        return jsonify({'success': False, 'error': 'Completed route history record not found'}), 404
    drv = db.session.get(User, da.driver_id) if da.driver_id else None
    stops = []
    if da.snapshot_template_id:
        snap = db.session.get(SavedTemplate, da.snapshot_template_id)
        if snap:
            try:
                stops = json.loads(snap.customers_json or '[]')
            except Exception:
                stops = []

    completed_customers = []
    skipped_customers = []
    cancelled_customers = []
    clean_stops = []
    seen_stop_ids = set()
    for idx, s in enumerate(stops):
        if not isinstance(s, dict):
            continue
        try:
            sid = int(s.get('id') or 0)
        except (ValueError, TypeError):
            sid = 0
        if sid <= -1000 or (s.get('name') or '').strip() == 'End Location / Depot':
            continue
        uniq_key = (sid if sid != 0 else None, idx if sid == 0 else None)
        if uniq_key in seen_stop_ids:
            continue
        seen_stop_ids.add(uniq_key)
        st = (s.get('status') or 'PENDING').strip().upper()
        conf = (s.get('confirmation') or 'NOT_CONFIRMED').strip().upper()
        entry = {
            'id': s.get('id'),
            'stop_number': s.get('stop_number') or (len(clean_stops) + 1),
            'name': s.get('name') or 'Customer',
            'address': s.get('address') or '',
            'phone': s.get('phone') or '',
            'status': 'CANCELLED' if (st == 'PENDING' and conf in ('CANCELLED', 'CANCELED')) else st,
            'confirmation': conf,
            'completed_at': s.get('completed_at'),
            'remarks': s.get('remarks') or s.get('reason') or '',
        }
        clean_stops.append(entry)
        if st == 'COMPLETED':
            completed_customers.append(entry)
        elif st == 'SKIPPED':
            skipped_customers.append(entry)
        elif conf in ('CANCELLED', 'CANCELED'):
            cancelled_customers.append(entry)

    hist_summary = _build_history_summary_item(da, driver_user=drv)
    return jsonify({
        'success': True,
        'history': hist_summary,
        'customers': clean_stops,
        'completed_customers': completed_customers,
        'skipped_customers': skipped_customers,
        'cancelled_customers': cancelled_customers,
    })


@app.route('/api/admin/route_history/<int:assign_id>', methods=['DELETE'])
@any_permission_required('routes.delete', 'templates.delete')
def api_admin_delete_route_history(assign_id):
    """Permanently delete a single COMPLETED route history record & its unshared snapshot with audit logging."""
    caller = get_authenticated_identity()
    if not caller or (caller.role or '').upper() != 'ADMIN':
        return jsonify({'success': False, 'error': 'Forbidden: Admin privileges required'}), 403

    da = db.session.get(DriverRouteAssignment, assign_id)
    if not da:
        return jsonify({'success': False, 'error': 'Route history record not found'}), 404
    if da.status != 'COMPLETED' or da.is_active_session:
        return jsonify({'success': False, 'error': 'Only completed historical routes can be deleted. Active and upcoming routes are protected.'}), 409

    snap_id = da.snapshot_template_id
    deleted_info = {
        'id': da.id,
        'driver_id': da.driver_id,
        'truck_id': da.truck_id,
        'route_name': da.route_name,
        'route_date': da.route_date,
        'completed_at': da.completed_at.isoformat() if da.completed_at else None,
    }

    try:
        db.session.delete(da)
        db.session.flush()

        # Delete route-specific assigned snapshot ONLY if it is an assigned instance not referenced elsewhere
        if snap_id:
            snap = db.session.get(SavedTemplate, snap_id)
            if snap and getattr(snap, 'is_assigned_instance', False):
                still_used_by_assign = DriverRouteAssignment.query.filter(
                    DriverRouteAssignment.snapshot_template_id == snap_id
                ).first()
                if not still_used_by_assign:
                    # Detach stale completed pointer on driver ONLY if no active pending stops remain on their truck
                    drv = db.session.get(User, deleted_info['driver_id']) if deleted_info['driver_id'] else None
                    if drv and drv.assigned_template_id == snap_id:
                        has_pending_on_truck = False
                        if drv.truck_id is not None:
                            has_pending_on_truck = any(
                                _is_actionable_pending_stop(c)
                                for c in Customer.query.filter(Customer.truck_id == drv.truck_id, Customer.id > -1000).all()
                            )
                        if not has_pending_on_truck:
                            drv.assigned_template_id = None
                    still_used_by_user = User.query.filter(User.assigned_template_id == snap_id).first()
                    if not still_used_by_user:
                        db.session.delete(snap)

        drv_user = db.session.get(User, deleted_info['driver_id']) if deleted_info['driver_id'] else None
        log_admin_action(
            acting_user=caller,
            action='ROUTE_HISTORY_DELETED',
            target_user=drv_user,
            details=(
                f"Deleted completed route history id={deleted_info['id']}, "
                f"route='{deleted_info['route_name']}', driver_id={deleted_info['driver_id']}, "
                f"truck_id={deleted_info['truck_id']}, completed_at={deleted_info['completed_at']}"
            )
        )
        db.session.commit()
    except Exception as del_err:
        db.session.rollback()
        return jsonify({'success': False, 'error': f'Failed to delete route history: {str(del_err)}'}), 500

    return jsonify({'success': True, 'deleted': deleted_info})


@app.route('/api/driver/routes/<int:assign_id>/start', methods=['POST'])
def api_driver_start_route(assign_id):
    auth_header = request.headers.get('Authorization', '')
    token = auth_header[7:].strip() if auth_header.startswith('Bearer ') else None
    token = token or request.headers.get('X-Driver-Token')
    caller = verify_auth_token(token) if token else (db.session.get(User, session.get('user_id')) if session.get('user_id') else None)
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver credentials required'}), 401

    with assignment_coordination_guard():
        da = db.session.get(DriverRouteAssignment, assign_id)
        if not da:
            return jsonify({'success': False, 'error': 'This route has not been assigned to you yet. Please contact your administrator.'}), 404
        if (caller.role or '').upper() != 'ADMIN' and da.driver_id != caller.id:
            return jsonify({'success': False, 'error': 'Forbidden: You cannot start another driver\'s route assignment'}), 403

        driver = db.session.get(User, da.driver_id)
        eff_truck_id = (driver.truck_id if driver and driver.truck_id is not None else da.truck_id)
        if eff_truck_id is None:
            return jsonify({'success': False, 'error': 'No truck assigned to this driver yet. Contact your administrator.'}), 400
        eff_truck_id = int(eff_truck_id)

        if da.status == 'COMPLETED':
            return jsonify({'success': False, 'error': 'This route is already completed and its history cannot be reset.'}), 400

        other_active = DriverRouteAssignment.query.filter(
            DriverRouteAssignment.driver_id == da.driver_id,
            DriverRouteAssignment.id != da.id,
            DriverRouteAssignment.is_active_session == True,
            DriverRouteAssignment.status == 'IN_PROGRESS'
        ).first()
        if other_active:
            all_other_stops = Customer.query.filter(Customer.truck_id == eff_truck_id, Customer.id > -1000).all()
            pending_other = [c for c in all_other_stops if _is_actionable_pending_stop(c)]
            if pending_other or not all_other_stops:
                return jsonify({
                    'success': False,
                    'code': 'ROUTE_ALREADY_IN_PROGRESS',
                    'active_assignment_id': other_active.id,
                    'active_route_name': other_active.route_name,
                    'error': f'Route Already In Progress: Please complete your current route ({other_active.route_name}) before starting another route.'
                }), 409
            other_active.status = 'COMPLETED'
            other_active.is_active_session = False
            if not other_active.completed_at:
                other_active.completed_at = datetime.datetime.now(datetime.timezone.utc)

        if da.status == 'IN_PROGRESS' and da.is_active_session and da.route_session_id:
            return jsonify({
                'success': True,
                'assignment': da.to_dict(),
                'route_session_id': da.route_session_id,
                'truck_id': eff_truck_id
            })

        snap = db.session.get(SavedTemplate, da.snapshot_template_id) if da.snapshot_template_id else None
        if not snap:
            return jsonify({'success': False, 'error': 'Assigned route snapshot is missing'}), 404

        snap_custs = json.loads(snap.customers_json or '[]')
        Customer.query.filter_by(truck_id=eff_truck_id).delete(synchronize_session=False)
        db.session.flush()

        existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
        max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
        if max_id < 0:
            max_id = 0
        max_id_tracker = [max_id]

        created_stops = []
        for idx, c in enumerate(snap_custs):
            raw_id = int(c.get('id') or (idx + 1))
            is_depot = (raw_id <= -1000 or c.get('name') == 'End Location / Depot')
            cid = allocate_customer_id(raw_id, is_depot, eff_truck_id, existing_ids, max_id_tracker)
            new_c = Customer(
                id=cid,
                name=c.get('name', 'Stop'),
                phone=c.get('phone'),
                address=c.get('address'),
                location_url=c.get('location_url'),
                lat=c.get('lat'),
                lng=c.get('lng'),
                status=c.get('status', 'PENDING'),
                truck_id=eff_truck_id,
                stop_number=c.get('stop_number') if c.get('stop_number') is not None else (idx + 1),
                confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
                deliver_bag=bool(c.get('deliver_bag', False)),
                customer_status=c.get('customer_status', 'ACTIVE'),
                geocode_quality=c.get('geocode_quality', 'UNKNOWN'),
                coord_source=c.get('coord_source', 'UNKNOWN'),
                is_manually_corrected=bool(c.get('is_manually_corrected', False)),
                master_customer_id=c.get('master_customer_id')
            )
            db.session.add(new_c)
            created_stops.append(new_c)

        new_sess_id = uuid.uuid4().hex
        da.truck_id = eff_truck_id
        da.status = 'IN_PROGRESS'
        da.is_active_session = True
        da.route_session_id = new_sess_id
        da.started_at = datetime.datetime.now(datetime.timezone.utc)
        if not da.route_date:
            da.route_date = da.started_at.strftime('%Y-%m-%d')
        if driver:
            driver.assigned_template_id = snap.id

        drv_live = db.session.get(DriverLiveState, da.driver_id)
        if drv_live:
            drv_live.active_route_session_id = new_sess_id
            drv_live.completed_route_session_id = None
            drv_live.completed_token_jti = None
            drv_live.route_completed_at = 0

        try:
            db.session.commit()
        except Exception as commit_err:
            db.session.rollback()
            return jsonify({
                'success': False,
                'code': 'ROUTE_ALREADY_IN_PROGRESS',
                'error': f'Route Already In Progress: Please complete your current route before starting another route. ({commit_err})'
            }), 409

    if not (app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False)):
        try:
            id_token = get_firebase_token()
            if id_token:
                firebase_url = get_firebase_rtdb_url()
                auth_q = get_firebase_auth_param(id_token)
                stops_dict = {}
                for c in created_stops:
                    stops_dict[str(c.id)] = {
                        'name': c.name, 'phone': c.phone, 'address': c.address,
                        'location_url': c.location_url, 'lat': c.lat, 'lng': c.lng,
                        'status': c.status, 'sequence': c.stop_number,
                        'confirmation': c.confirmation or 'NOT_CONFIRMED',
                        'deliver_bag': bool(c.deliver_bag),
                        'customer_status': c.customer_status or 'ACTIVE'
                    }
                requests.put(
                    f"{firebase_url}/routes/route_{eff_truck_id}.json?{auth_q}",
                    json={'stops': stops_dict, 'route_session_id': new_sess_id, 'route_name': da.route_name},
                    timeout=4
                )
        except Exception as fb_err:
            app.logger.debug(f"Start route Firebase sync note: {fb_err}")

    return jsonify({
        'success': True,
        'assignment': da.to_dict(),
        'route_session_id': new_sess_id,
        'truck_id': eff_truck_id,
        'customers': [{
            'id': c.id, 'name': c.name, 'lat': c.lat, 'lng': c.lng,
            'status': c.status, 'stop_number': c.stop_number
        } for c in created_stops]
    })


@app.route('/api/mark_stop_status', methods=['POST'])
def mark_stop_status():
    """
    Direct high-priority endpoint for the driver app to report stop completion / skip.
    Updates the SQL database and immediately pushes to Firebase Realtime Database
    over REST, ensuring zero-delay updates even if the driver's WebSocket was idle.
    """
    data = request.get_json(silent=True) or {}
    truck_id = data.get('truck_id')
    driver_id = data.get('driver_id')
    stop_id = data.get('stop_id') or data.get('customer_id')
    status = (data.get('status') or 'COMPLETED').upper()
    updates = data.get('updates') or {}

    VALID_STOP_STATUSES = {'COMPLETED', 'SKIPPED', 'PENDING'}
    if status not in VALID_STOP_STATUSES:
        return jsonify({'error': f"Invalid stop status '{status}'. Valid statuses: {sorted(list(VALID_STOP_STATUSES))}"}), 400

    # Authenticate caller
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Driver-Token')
    
    caller = None
    if token:
        caller = verify_auth_token(token)
    elif session.get('user_id'):
        caller = db.session.get(User, session.get('user_id'))

    if not caller:
        return jsonify({'error': 'Unauthorized: Valid driver or admin authentication required'}), 401

    if caller.role != 'ADMIN':
        if truck_id and caller.truck_id and int(caller.truck_id) != int(truck_id):
            return jsonify({'error': 'Forbidden: Driver is not assigned to this truck'}), 403
        req_assign_id = data.get('assignment_id')
        req_sess_id = data.get('route_session_id')
        if req_assign_id is not None or req_sess_id:
            active_da = DriverRouteAssignment.query.filter_by(
                driver_id=caller.id,
                status='IN_PROGRESS',
                is_active_session=True
            ).first()
            if active_da:
                if req_assign_id is not None and str(req_assign_id) != str(active_da.id):
                    return jsonify({
                        'success': False,
                        'code': 'ROUTE_ALREADY_IN_PROGRESS',
                        'active_assignment_id': active_da.id,
                        'active_route_name': active_da.route_name,
                        'error': f'Route Already In Progress: Please complete your current route ({active_da.route_name}) before modifying another route.'
                    }), 409
                if req_sess_id and active_da.route_session_id and str(req_sess_id) != str(active_da.route_session_id):
                    return jsonify({
                        'success': False,
                        'code': 'ROUTE_ALREADY_IN_PROGRESS',
                        'active_assignment_id': active_da.id,
                        'active_route_name': active_da.route_name,
                        'error': f'Route Already In Progress: Stop updates are locked to your active route ({active_da.route_name}).'
                    }), 409
    elif not getattr(caller, 'is_superadmin', False):
        if not (user_has_permission(caller, 'routes.edit') or user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: You do not have permission to update stop status'}), 403
    
    per_stop_statuses = {}
    if stop_id is not None:
        try:
            per_stop_statuses[int(stop_id)] = status
        except (ValueError, TypeError):
            pass
            
    if isinstance(updates, dict):
        for k, v in updates.items():
            if isinstance(k, str) and '/status' in k:
                sid_str = k.split('/')[0]
                try:
                    sid_int = int(sid_str)
                except (ValueError, TypeError):
                    continue
                val_status = str(v or status).upper()
                if val_status in VALID_STOP_STATUSES:
                    per_stop_statuses[sid_int] = val_status
                
    eff_truck_id = truck_id or getattr(caller, 'truck_id', None)
    updated_ids = []
    already_completed = False
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    active_assign_id = None
    if per_stop_statuses:
        with assignment_coordination_guard():
            q = Customer.query.filter(Customer.id.in_(list(per_stop_statuses.keys())))
            if caller.role != 'ADMIN' and eff_truck_id:
                q = q.filter(Customer.truck_id == int(eff_truck_id))
            matching_rows = q.all()
            changed_any = False
            for row in matching_rows:
                target_status = per_stop_statuses.get(row.id, status)
                cur_status = (row.status or 'PENDING').upper()
                # Idempotent & monotonic: do not regress an already-COMPLETED stop back to PENDING via duplicate/stale calls
                if cur_status == target_status:
                    updated_ids.append(row.id)
                elif cur_status == 'COMPLETED' and target_status == 'PENDING':
                    updated_ids.append(row.id)
                else:
                    # Only mutate status; preserve truck_id, stop_number, coords, confirmation, metadata
                    row.status = target_status
                    changed_any = True
                    updated_ids.append(row.id)
                if not eff_truck_id and row.truck_id is not None:
                    eff_truck_id = row.truck_id
            already_completed = bool(matching_rows) and not changed_any and status in ('COMPLETED', 'SKIPPED')

            # Keep the active DriverRouteAssignment's snapshot synchronized with completed/skipped stop statuses
            if eff_truck_id is not None and matching_rows:
                active_da = DriverRouteAssignment.query.filter_by(
                    truck_id=int(eff_truck_id),
                    status='IN_PROGRESS',
                    is_active_session=True
                ).first()
                if active_da:
                    active_assign_id = active_da.id
                    if active_da.snapshot_template_id:
                        snap = db.session.get(SavedTemplate, active_da.snapshot_template_id)
                        if snap and snap.customers_json:
                            try:
                                snap_custs = json.loads(snap.customers_json or '[]')
                                row_status_by_id = {str(r.id): r.status for r in matching_rows}
                                row_seq_by_id = {(r.name, r.stop_number): r.status for r in matching_rows}
                                snap_dirty = False
                                for sc in snap_custs:
                                    sc_id = str(sc.get('id'))
                                    new_st = row_status_by_id.get(sc_id) or row_seq_by_id.get((sc.get('name'), sc.get('stop_number')))
                                    if new_st and sc.get('status') != new_st:
                                        sc['status'] = new_st
                                        if new_st in ('COMPLETED', 'SKIPPED'):
                                            sc['completed_at'] = now_iso
                                        snap_dirty = True
                                if snap_dirty:
                                    snap.customers_json = json.dumps(snap_custs)
                            except Exception:
                                pass

            if matching_rows:
                db.session.commit()
        
    now_ms = int(time.time() * 1000)
    try:
        import requests
        firebase_url = get_firebase_rtdb_url()
        id_token = get_firebase_token()
        if id_token and eff_truck_id:
            fb_patch = {}
            for sid, sid_status in per_stop_statuses.items():
                if not updated_ids or sid in updated_ids:
                    fb_patch[f"{sid}/status"] = sid_status
            if fb_patch:
                requests.patch(
                    f"{firebase_url}/routes/route_{eff_truck_id}/stops.json?{get_firebase_auth_param(id_token)}",
                    json=fb_patch,
                    timeout=5
                )
            touch = {
                "lastStopAction": now_ms
            }
            requests.patch(f"{firebase_url}/trucks/{eff_truck_id}.json?{get_firebase_auth_param(id_token)}", json=touch, timeout=4)
            if driver_id:
                requests.patch(f"{firebase_url}/driver_locations/{driver_id}.json?{get_firebase_auth_param(id_token)}", json=touch, timeout=4)
    except Exception as e:
        print("mark_stop_status Firebase sync error:", e)

    route_completed = False
    remaining_pending = None
    auto_offline = False
    if eff_truck_id is not None and (updated_ids or per_stop_statuses):
        try:
            all_truck_stops = Customer.query.filter(
                Customer.truck_id == int(eff_truck_id),
                Customer.id > -1000
            ).all()
            if all_truck_stops:
                remaining_list = [c for c in all_truck_stops if _is_actionable_pending_stop(c)]
                remaining_pending = len(remaining_list)
                if remaining_pending == 0:
                    target_drv = None
                    if caller.role != 'ADMIN':
                        target_drv = caller
                    elif driver_id:
                        try:
                            target_drv = db.session.get(User, int(driver_id))
                        except (ValueError, TypeError):
                            target_drv = None
                    if not target_drv:
                        target_drv = User.query.filter(
                            User.role == 'DRIVER',
                            User.truck_id == int(eff_truck_id),
                            User.is_active == True
                        ).first()
                    if target_drv:
                        req_jti_ms = _extract_token_jti(token) if token else None
                        _finalize_completed_driver_route(target_drv, int(eff_truck_id), now_ms=now_ms, req_jti=req_jti_ms)
                    route_completed = True
                    auto_offline = True
        except Exception as fin_err:
            app.logger.warning(f"mark_stop_status finalization warning: {fin_err}")

    return jsonify({
        'success': True,
        'updated': updated_ids or list(per_stop_statuses.keys()),
        'status': status,
        'already_completed': already_completed,
        'assignment_id': active_assign_id,
        'route_completed': route_completed,
        'remaining_pending': remaining_pending,
        'auto_offline': auto_offline
    })


@app.route('/api/live_route_sync')
def live_route_sync():
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
        
    if caller.role == 'ADMIN':
        if not (user_has_permission(caller, 'tracking.view_map') or user_has_permission(caller, 'tracking.view_driver_progress') or user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: Insufficient permissions to access live tracking data'}), 403
        custs = Customer.query.filter(Customer.truck_id != None).all()
    elif caller.role == 'DRIVER':
        if not caller.truck_id:
            return jsonify({'success': True, 'routes': {}, 'depot_start': None})
        custs = Customer.query.filter(Customer.truck_id == caller.truck_id).all()
    else:
        return jsonify({'error': 'Forbidden: Access denied'}), 403

    routes = {}
    for c in custs:
        rk = f"route_{c.truck_id}"
        if rk not in routes:
            routes[rk] = {"stops": {}}
        routes[rk]["stops"][str(c.id)] = {
            "id": c.id,
            "status": c.status or "PENDING",
            "confirmation": c.confirmation or "NOT_CONFIRMED",
            "deliver_bag": bool(getattr(c, "deliver_bag", False)),
            "sequence": c.stop_number,
            "name": c.name,
            "customer_status": c.customer_status or "ACTIVE",
            "lat": c.lat,
            "lng": c.lng,
            "address": c.address or "",
            "phone": c.phone or ""
        }

    depot_start_lat = Metadata.query.filter_by(key='depot_lat').first()
    depot_start_lng = Metadata.query.filter_by(key='depot_lng').first()
    depot_start = None
    if depot_start_lat and depot_start_lng and depot_start_lat.value and depot_start_lng.value:
        try:
            depot_start = {"lat": float(depot_start_lat.value), "lng": float(depot_start_lng.value)}
        except (ValueError, TypeError):
            pass

    fleet_snap = build_fleet_telemetry_snapshot()
    if caller.role == 'DRIVER':
        fleet_snap = {str(caller.truck_id): fleet_snap[str(caller.truck_id)]} if (caller.truck_id and str(caller.truck_id) in fleet_snap) else {}

    return jsonify({
        'success': True,
        'routes': routes,
        'depot_start': depot_start,
        'fleet_telemetry': fleet_snap
    })


@app.route('/api/live_fleet_status', methods=['GET'])
def live_fleet_status():
    """Authoritative backend telemetry & online/location availability state per active truck."""
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
    if caller.role != 'ADMIN':
        return jsonify({'error': 'Forbidden: Admin privileges required'}), 403
    if not (user_has_permission(caller, 'tracking.view_map') or user_has_permission(caller, 'tracking.view_driver_progress') or user_has_permission(caller, 'routes.view')):
        return jsonify({'error': 'Forbidden: Missing tracking view permission'}), 403

    if caller.role == 'ADMIN':
        if not (user_has_permission(caller, 'tracking.view_map') or
                user_has_permission(caller, 'tracking.view_trucks') or
                user_has_permission(caller, 'tracking.view_driver_progress') or
                user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: Insufficient permissions'}), 403
        return jsonify({
            'success': True,
            'server_time': int(time.time() * 1000),
            'fleet_telemetry': build_fleet_telemetry_snapshot(),
            'drivers': build_live_drivers_summary()
        })
    elif caller.role == 'DRIVER':
        snap = build_fleet_telemetry_snapshot()
        filtered = {str(caller.truck_id): snap[str(caller.truck_id)]} if (caller.truck_id and str(caller.truck_id) in snap) else {}
        return jsonify({
            'success': True,
            'server_time': int(time.time() * 1000),
            'fleet_telemetry': filtered
        })
    return jsonify({'error': 'Forbidden: Access denied'}), 403


def _is_valid_rtdb_key(k):
    if not isinstance(k, str) or not (1 <= len(k) <= 128):
        return False
    return not any(ch in k for ch in '.#$[]/')


@app.route('/api/admin/chat/<int:truck_id>', methods=['GET'])
@permission_required('tracking.driver_chat')
def api_admin_chat_history(truck_id):
    if truck_id <= 0:
        return jsonify({'success': False, 'error': 'Invalid truck_id'}), 400
    id_token = get_firebase_token()
    if not id_token:
        return jsonify({'success': False, 'error': 'Firebase Admin authentication unavailable'}), 503
    firebase_url = get_firebase_rtdb_url()
    try:
        resp = _fb_http_get(
            f"{firebase_url}/trucks/{truck_id}/messages.json?{get_firebase_auth_param(id_token)}",
            timeout=6
        )
        if resp.status_code != 200:
            return jsonify({'success': False, 'error': f'Firebase read failed (HTTP {resp.status_code})'}), 502
        data = resp.json()
        return jsonify({'success': True, 'truck_id': truck_id, 'messages': data if isinstance(data, dict) else {}})
    except Exception as exc:
        app.logger.warning(f"Admin chat read failed for truck {truck_id}: {exc}")
        return jsonify({'success': False, 'error': 'Failed to load chat history from Firebase'}), 502


@app.route('/api/admin/chat/send', methods=['POST'])
@permission_required('tracking.driver_chat')
def api_admin_chat_send():
    caller = get_authenticated_identity()
    if not caller or (caller.role or '').strip().upper() != 'ADMIN' or not getattr(caller, 'is_active', True):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    payload = request.get_json(silent=True) or {}
    raw_tid = payload.get('truck_id')
    try:
        truck_id = int(raw_tid)
        if truck_id <= 0:
            raise ValueError()
    except Exception:
        return jsonify({'success': False, 'error': 'Valid positive truck_id required'}), 400

    text_val = str(payload.get('text') or '').strip()
    if not text_val or len(text_val) > 1000:
        return jsonify({'success': False, 'error': 'Message text must be between 1 and 1000 characters'}), 400

    id_token = get_firebase_token()
    if not id_token:
        return jsonify({'success': False, 'error': 'Firebase Admin authentication unavailable'}), 503

    ts_ms = int(time.time() * 1000)
    msg_key = f"-{ts_ms}_{_secrets.token_hex(4)}"
    sender_name = ((caller.name or caller.username or 'Dispatch').strip()[:100]) or 'Dispatch'
    new_msg = {
        'sender': 'admin',
        'senderName': sender_name,
        'text': text_val,
        'timestamp': ts_ms,
        'read': False
    }
    latest_alert = {
        'msgKey': msg_key,
        'sender': 'admin',
        'senderName': sender_name,
        'text': text_val,
        'timestamp': ts_ms,
        'read': False
    }

    firebase_url = get_firebase_rtdb_url()
    try:
        resp = _fb_http_patch(
            f"{firebase_url}/trucks/{truck_id}.json?{get_firebase_auth_param(id_token)}",
            json={
                f"messages/{msg_key}": new_msg,
                "latest_alert": latest_alert
            },
            timeout=6
        )
        if resp.status_code != 200:
            return jsonify({'success': False, 'error': f'Firebase write rejected (HTTP {resp.status_code})'}), 502
        return jsonify({
            'success': True,
            'truck_id': truck_id,
            'message_id': msg_key,
            'message': new_msg
        })
    except Exception as exc:
        app.logger.warning(f"Admin chat write failed for truck {truck_id}: {exc}")
        return jsonify({'success': False, 'error': 'Failed to send message to Firebase'}), 502


@app.route('/api/admin/chat/mark_read', methods=['POST'])
@permission_required('tracking.driver_chat')
def api_admin_chat_mark_read():
    caller = get_authenticated_identity()
    if not caller or (caller.role or '').strip().upper() != 'ADMIN' or not getattr(caller, 'is_active', True):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401

    payload = request.get_json(silent=True) or {}
    try:
        truck_id = int(payload.get('truck_id'))
        if truck_id <= 0:
            raise ValueError()
    except Exception:
        return jsonify({'success': False, 'error': 'Valid positive truck_id required'}), 400

    msg_ids = payload.get('message_ids') or []
    if not isinstance(msg_ids, list):
        return jsonify({'success': False, 'error': 'message_ids must be a list'}), 400

    clean_ids = [m for m in msg_ids if _is_valid_rtdb_key(m)]
    if not clean_ids:
        return jsonify({'success': True, 'updated': 0})

    id_token = get_firebase_token()
    if not id_token:
        return jsonify({'success': False, 'error': 'Firebase Admin authentication unavailable'}), 503

    patch_body = {f"messages/{mid}/read": True for mid in clean_ids}
    firebase_url = get_firebase_rtdb_url()
    try:
        resp = _fb_http_patch(
            f"{firebase_url}/trucks/{truck_id}.json?{get_firebase_auth_param(id_token)}",
            json=patch_body,
            timeout=6
        )
        if resp.status_code != 200:
            return jsonify({'success': False, 'error': f'Firebase mark_read rejected (HTTP {resp.status_code})'}), 502
        return jsonify({'success': True, 'updated': len(clean_ids)})
    except Exception as exc:
        app.logger.warning(f"Admin chat mark_read failed for truck {truck_id}: {exc}")
        return jsonify({'success': False, 'error': 'Failed to update read receipts'}), 502


def haversine_distance_m(lat1, lon1, lat2, lon2):
    import math
    R = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * R * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def get_or_compute_route_geometry(truck_id, mode='active', force_refresh=False):
    """
    Computes or retrieves cached road-following GeoJSON geometry for a truck's assigned route.
    Guarantees:
    1. Preserves exact assigned stop sequence from stop_number.
    2. Filters invalid/missing coordinates safely.
    3. Deduplicates consecutive coordinates within 15 meters to eliminate circular U-turn loops at co-located stops.
    4. Chunks into slices of <= 25 waypoints for reliable OSRM routing.
    5. Caches the stitched GeoJSON in Metadata table keyed by coordinate sequence hash.
    6. Falls back safely and visibly to stop sequence lines if external routing APIs are unreachable.
    """
    import hashlib
    import json
    import requests

    query = Customer.query.filter_by(truck_id=truck_id)
    if mode == 'active':
        query = query.filter((Customer.confirmation != 'CANCELLED') | (Customer.id <= -1000))
    elif mode == 'remaining':
        query = query.filter((Customer.confirmation != 'CANCELLED') | (Customer.deliver_bag == True) | (Customer.id <= -1000))
    custs = query.order_by(Customer.stop_number.asc()).all()

    if mode == 'remaining':
        def _is_pending_customer(c):
            if c.id is not None and c.id <= -1000 or c.name == 'End Location / Depot':
                return False
            if (c.customer_status or 'ACTIVE').strip().upper() == 'INACTIVE':
                return False
            st = (c.status or 'PENDING').strip().upper()
            conf = (c.confirmation or 'NOT_CONFIRMED').strip().upper()
            if st in ('COMPLETED', 'DONE', 'COMPLETE', 'SKIPPED', 'SKIP', 'CANCELLED', 'CANCELED'):
                return False
            if conf in ('CANCELLED', 'CANCELED') and not bool(getattr(c, 'deliver_bag', False)):
                return False
            return True

        pending_custs = [c for c in custs if _is_pending_customer(c)]
        depot_custs = [c for c in custs if (c.id is not None and c.id <= -1000) or c.name == 'End Location / Depot']
        if not pending_custs:
            return {
                'success': True,
                'geometry': None,
                'is_road_geometry': False,
                'waypoint_count': 0,
                'total_stops': 0,
                'remaining_count': 0,
                'stops': []
            }
        custs = pending_custs + depot_custs

    if not custs:
        return {
            'success': False,
            'error': f'No assigned stops found for Truck {truck_id}',
            'geometry': None,
            'is_road_geometry': False
        }

    raw_waypoints = []
    ordered_stops = []
    for c in custs:
        if c.lat is not None and c.lng is not None:
            try:
                lat = float(c.lat)
                lng = float(c.lng)
                if -90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0 and (lat != 0.0 or lng != 0.0):
                    raw_waypoints.append((lat, lng))
                    ordered_stops.append({
                        'id': c.id,
                        'name': c.name,
                        'sequence': c.stop_number,
                        'lat': lat,
                        'lng': lng,
                        'confirmation': c.confirmation or 'NOT_CONFIRMED',
                        'status': c.status or 'PENDING'
                    })
            except (ValueError, TypeError):
                continue

    if len(raw_waypoints) < 2:
        return {
            'success': True,
            'geometry': {
                'type': 'LineString',
                'coordinates': [[pt[1], pt[0]] for pt in raw_waypoints]
            },
            'is_road_geometry': False,
            'waypoint_count': len(raw_waypoints),
            'stops': ordered_stops
        }

    # Deduplicate consecutive identical/near-identical coordinates (< 15 meters)
    routing_waypoints = []
    for pt in raw_waypoints:
        if not routing_waypoints:
            routing_waypoints.append(pt)
        else:
            prev = routing_waypoints[-1]
            if haversine_distance_m(prev[0], prev[1], pt[0], pt[1]) > 15.0:
                routing_waypoints.append(pt)

    # Check Cache
    sig_str = f"t{truck_id}_m{mode}:" + "|".join([f"{pt[0]:.5f},{pt[1]:.5f}" for pt in routing_waypoints])
    sig_hash = hashlib.md5(sig_str.encode('utf-8')).hexdigest()
    cache_key = f"route_geo_{truck_id}_{sig_hash}"

    if not force_refresh:
        cached_meta = Metadata.query.filter_by(key=cache_key).first()
        if cached_meta and cached_meta.value:
            try:
                cached_geo = json.loads(cached_meta.value)
                return {
                    'success': True,
                    'geometry': cached_geo,
                    'is_road_geometry': True,
                    'waypoint_count': len(routing_waypoints),
                    'total_stops': len(raw_waypoints),
                    'cached': True,
                    'stops': ordered_stops
                }
            except Exception:
                pass

    # Route via OSRM in chunks of <= 25 waypoints
    chunk_size = 25
    chunks = []
    for i in range(0, len(routing_waypoints) - 1, chunk_size - 1):
        chunk = routing_waypoints[i: i + chunk_size]
        if len(chunk) >= 2:
            chunks.append(chunk)

    merged_coords = []
    all_chunks_ok = True

    for idx, ch in enumerate(chunks):
        coords_str = ";".join([f"{pt[1]:.6f},{pt[0]:.6f}" for pt in ch])
        osrm_url = f"https://router.project-osrm.org/route/v1/driving/{coords_str}?overview=full&geometries=geojson"
        try:
            resp = requests.get(osrm_url, headers={'User-Agent': 'TrashTrekyx-Optimizer/2.0'}, timeout=8)
            if resp.status_code == 200:
                data = resp.json()
                if data.get('code') == 'Ok' and data.get('routes') and data['routes'][0].get('geometry'):
                    chunk_geo = data['routes'][0]['geometry']['coordinates']
                    if idx == 0 or len(merged_coords) == 0:
                        merged_coords.extend(chunk_geo)
                    else:
                        merged_coords.extend(chunk_geo[1:])
                else:
                    all_chunks_ok = False
                    break
            else:
                all_chunks_ok = False
                break
        except Exception as e:
            app.logger.warning(f"OSRM chunk routing error for Truck {truck_id}: {e}")
            all_chunks_ok = False
            break

    if all_chunks_ok and merged_coords:
        final_geojson = {
            'type': 'LineString',
            'coordinates': merged_coords
        }
        try:
            existing_meta = Metadata.query.filter_by(key=cache_key).first()
            if existing_meta:
                existing_meta.value = json.dumps(final_geojson)
            else:
                db.session.add(Metadata(key=cache_key, value=json.dumps(final_geojson)))
            db.session.commit()
        except Exception as commit_err:
            db.session.rollback()
            app.logger.warning(f"Failed to cache route geometry: {commit_err}")

        return {
            'success': True,
            'geometry': final_geojson,
            'is_road_geometry': True,
            'waypoint_count': len(routing_waypoints),
            'total_stops': len(raw_waypoints),
            'cached': False,
            'stops': ordered_stops
        }

    # Fallback: Straight-line stop sequence
    fallback_geojson = {
        'type': 'LineString',
        'coordinates': [[pt[1], pt[0]] for pt in routing_waypoints]
    }
    return {
        'success': True,
        'geometry': fallback_geojson,
        'is_road_geometry': False,
        'warning': 'Road routing service temporarily unavailable. Displaying stop sequence fallback.',
        'waypoint_count': len(routing_waypoints),
        'total_stops': len(raw_waypoints),
        'cached': False,
        'stops': ordered_stops
    }


@app.route('/api/route_geometry/<int:truck_id>', methods=['GET'])
def api_route_geometry(truck_id):
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid authentication required'}), 401
        
    if caller.role == 'DRIVER':
        if not caller.truck_id or int(caller.truck_id) != int(truck_id):
            return jsonify({'error': 'Forbidden: Access limited to assigned truck'}), 403
    elif caller.role == 'ADMIN':
        if not (user_has_permission(caller, 'tracking.view_map') or user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: Insufficient permissions to view route geometry'}), 403
    else:
        return jsonify({'error': 'Forbidden: Access denied'}), 403

    mode = request.args.get('mode', 'active')
    force = request.args.get('force', 'false').lower() in ('true', '1', 'yes')
    res = get_or_compute_route_geometry(truck_id, mode=mode, force_refresh=force)
    return jsonify(res)


@app.route('/api/driver/telemetry_sync', methods=['POST'])
def driver_telemetry_sync():
    """
    Durable offline GPS telemetry synchronization endpoint.
    Receives batched GPS records collected while offline or live.
    Guarantees:
    1. Caller authentication (driver or admin).
    2. Idempotency via unique event_id deduplication.
    3. Coordinate sanity validation (bounds check [-90,90], [-180,180], reject Null Island).
    4. Durable storage in TruckTelemetryHistory.
    5. Strict Ordering Rule: Firebase RTDB /trucks/{truck_id} live position is only updated
       if the batch's newest capture_time is >= the current live position timestamp in RTDB.
       Historical offline backlogs will never overwrite a more recent live position.
    """
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Driver-Token')
    
    caller = None
    if token:
        caller = verify_auth_token(token)
    elif session.get('user_id'):
        caller = db.session.get(User, session.get('user_id'))
        
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver or admin token required'}), 401

    payload = request.get_json(silent=True) or {}
    records = payload.get('records', [])
    if not isinstance(records, list):
        return jsonify({'error': 'Invalid payload format: records must be an array'}), 400

    if not records:
        return jsonify({'success': True, 'synced_count': 0, 'deduplicated_count': 0, 'rejected_count': 0, 'total_received': 0})

    saved_count = 0
    duplicate_count = 0
    rejected_count = 0
    truck_latest_fixes = {}

    batch_event_ids = [str(r.get('event_id')).strip() for r in records if r.get('event_id')]
    existing_ids = set()
    if batch_event_ids:
        try:
            found = db.session.query(TruckTelemetryHistory.event_id).filter(TruckTelemetryHistory.event_id.in_(batch_event_ids)).all()
            existing_ids = {row[0] for row in found}
        except Exception as e:
            app.logger.warning(f"Error querying existing event_ids: {e}")

    new_entities = []

    for r in records:
        if not isinstance(r, dict):
            rejected_count += 1
            continue

        event_id = str(r.get('event_id') or '').strip()
        if not event_id:
            event_id = str(uuid.uuid4())

        if event_id in existing_ids:
            duplicate_count += 1
            continue

        try:
            lat = float(r.get('latitude', 0.0))
            lng = float(r.get('longitude', 0.0))
        except (ValueError, TypeError):
            rejected_count += 1
            continue

        # Coordinate bounds and Null Island validation
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
            rejected_count += 1
            continue
        if abs(lat) < 0.0001 and abs(lng) < 0.0001:
            rejected_count += 1
            continue

        # Truck assignment authorization check
        raw_truck_id = r.get('truck_id')
        try:
            record_truck_id = int(raw_truck_id) if raw_truck_id is not None and str(raw_truck_id).strip() != '' else None
        except (ValueError, TypeError):
            record_truck_id = None

        if caller.role != 'ADMIN':
            assigned_truck = caller.truck_id
            if assigned_truck is None:
                rejected_count += 1
                continue
            if record_truck_id is not None and int(record_truck_id) != int(assigned_truck):
                rejected_count += 1
                continue
            if record_truck_id is None:
                record_truck_id = int(assigned_truck)

        if record_truck_id is None:
            rejected_count += 1
            continue

        driver_id_val = caller.id
        if caller.role == 'ADMIN' and r.get('driver_id'):
            try:
                driver_id_val = int(r.get('driver_id'))
            except (ValueError, TypeError):
                driver_id_val = caller.id

        raw_ct = r.get('capture_time')
        now_ms_rec = int(time.time() * 1000)
        if raw_ct is None or str(raw_ct).strip() == '':
            capture_time = now_ms_rec
        else:
            norm_ct, ct_ok, _ = normalize_timestamp_ms(raw_ct, now_ms=now_ms_rec, allow_legacy_small_int=True)
            if not ct_ok:
                rejected_count += 1
                continue
            capture_time = norm_ct

        speed_val = None
        if r.get('speed') is not None:
            try: speed_val = float(r.get('speed'))
            except (ValueError, TypeError): pass

        bearing_val = None
        if r.get('bearing') is not None:
            try: bearing_val = float(r.get('bearing'))
            except (ValueError, TypeError): pass

        accuracy_val = None
        if r.get('accuracy') is not None:
            try: accuracy_val = float(r.get('accuracy'))
            except (ValueError, TypeError): pass

        seq_val = None
        if r.get('sequence_number') is not None:
            try: seq_val = int(r.get('sequence_number'))
            except (ValueError, TypeError): pass

        entity = TruckTelemetryHistory(
            event_id=event_id,
            driver_id=driver_id_val,
            truck_id=record_truck_id,
            assignment_id=str(r.get('assignment_id') or ''),
            latitude=lat,
            longitude=lng,
            accuracy=accuracy_val,
            speed=speed_val,
            bearing=bearing_val,
            provider=str(r.get('provider') or 'fused')[:32],
            capture_time=capture_time,
            sequence_number=seq_val
        )
        new_entities.append(entity)
        existing_ids.add(event_id)
        saved_count += 1

        # Track latest fix per truck in this batch
        if record_truck_id not in truck_latest_fixes or capture_time > truck_latest_fixes[record_truck_id]['capture_time']:
            truck_latest_fixes[record_truck_id] = {
                'latitude': lat,
                'longitude': lng,
                'accuracy': accuracy_val,
                'speed': speed_val,
                'bearing': bearing_val,
                'capture_time': capture_time,
                'driver_id': driver_id_val
            }

    if new_entities:
        try:
            db.session.bulk_save_objects(new_entities)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            app.logger.error(f"Error persisting telemetry batch: {e}")
            return jsonify({'error': 'Database error persisting telemetry'}), 500

    # Strict Ordering Update for SQL Live State & Firebase RTDB
    firebase_url = get_firebase_rtdb_url()
    now_ms = int(time.time() * 1000)
    fixes_for_rtdb = []

    for tid, latest_fix in truck_latest_fixes.items():
        drv_id = int(latest_fix.get('driver_id') or caller.id)
        existing_st = db.session.get(DriverLiveState, drv_id)
        prev_sql_loc_ts = int(existing_st.location_at or 0) if (existing_st and existing_st.truck_id == tid) else 0
        logged_out_at_ms = int(getattr(existing_st, 'logged_out_at', 0) or 0) if existing_st else 0
        route_completed_at_ms = int(getattr(existing_st, 'route_completed_at', 0) or 0) if existing_st else 0
        completed_sess_id = getattr(existing_st, 'completed_route_session_id', None) if existing_st else None
        if existing_st and existing_st.status == 'offline':
            if int(latest_fix['capture_time']) <= max(logged_out_at_ms, route_completed_at_ms):
                # Stale pre-logout / pre-completion fix: historical TruckTelemetryHistory is preserved, but do not flip offline driver back online
                continue
            if completed_sess_id and not getattr(existing_st, 'active_route_session_id', None):
                # Completed route cannot be flipped back online by leftover uploads until a new route/login begins
                continue

        fix_age = max(0, now_ms - int(latest_fix['capture_time']))
        if fix_age <= GPS_FRESHNESS_THRESHOLD_MS:
            fix_status = 'online'
            fix_loc_avail = True
            fix_hb = max(now_ms, int(latest_fix['capture_time']))
        elif fix_age <= OFFLINE_PRESENCE_CUTOFF_MS:
            fix_status = 'stale'
            fix_loc_avail = False
            fix_hb = int(latest_fix['capture_time'])
        else:
            fix_status = 'offline'
            fix_loc_avail = False
            fix_hb = int(latest_fix['capture_time'])
        s_speed, s_heading, s_acc = _clamp_firebase_telemetry_values(
            latest_fix.get('speed'), latest_fix.get('bearing'), latest_fix.get('accuracy')
        )
        upsert_driver_live_state(
            driver_id=drv_id,
            truck_id=tid,
            status=fix_status,
            location_available=fix_loc_avail,
            gps_permission='granted',
            latitude=latest_fix['latitude'],
            longitude=latest_fix['longitude'],
            accuracy=s_acc,
            speed=s_speed,
            heading=s_heading,
            heartbeat_at=fix_hb,
            location_at=int(latest_fix['capture_time']),
            commit=True
        )
        # Skip Firebase RTDB mirror if SQL already held a strictly newer fix
        if int(latest_fix['capture_time']) >= prev_sql_loc_ts:
            fixes_for_rtdb.append((tid, dict(latest_fix)))

    if fixes_for_rtdb:
        def _sync_fixes_to_rtdb(fixes_list, ref_now_ms):
            try:
                id_token = get_firebase_token()
                if not id_token:
                    return
                auth_q = get_firebase_auth_param(id_token)
                for rt_tid, fix_obj in fixes_list:
                    try:
                        t_resp = _fb_http_get(f"{firebase_url}/trucks/{rt_tid}.json?{auth_q}", timeout=2)
                        existing_ts = 0
                        if t_resp.status_code == 200 and t_resp.json():
                            t_data = t_resp.json()
                            ex_coords_ok, _, _ = is_valid_gps_coord(
                                t_data.get('currentLat') if t_data.get('currentLat') is not None else t_data.get('lat'),
                                t_data.get('currentLng') if t_data.get('currentLng') is not None else t_data.get('lng')
                            )
                            ex_ts_raw = t_data.get('gpsTimestamp') or (t_data.get('timestamp') if ex_coords_ok else None)
                            ex_norm, ex_ok, _ = normalize_timestamp_ms(
                                ex_ts_raw,
                                now_ms=ref_now_ms,
                                allow_legacy_small_int=True
                            )
                            existing_ts = ex_norm if ex_ok else 0

                        if fix_obj['capture_time'] >= existing_ts:
                            cur_ms = int(time.time() * 1000)
                            fix_age = max(0, cur_ms - int(fix_obj['capture_time']))
                            is_fresh_fix = fix_age <= GPS_FRESHNESS_THRESHOLD_MS
                            status_str = "online" if is_fresh_fix else "offline"
                            sp, hd, ac = _clamp_firebase_telemetry_values(
                                fix_obj.get('speed'), fix_obj.get('bearing'), fix_obj.get('accuracy')
                            )
                            patch_payload = {
                                "currentLat": fix_obj['latitude'],
                                "currentLng": fix_obj['longitude'],
                                "speed": sp,
                                "heading": hd,
                                "accuracy": ac,
                                "gpsTimestamp": int(fix_obj['capture_time']),
                                "timestamp": int(fix_obj['capture_time']),
                                "lastUpdated": int(fix_obj['capture_time']),
                                "locationAvailable": is_fresh_fix,
                                "locationError": None,
                                "status": status_str
                            }
                            p_trk = _fb_http_patch(f"{firebase_url}/trucks/{rt_tid}.json?{auth_q}", json=patch_payload, timeout=2)
                            if getattr(p_trk, 'status_code', 200) >= 400:
                                app.logger.warning(f"[TELEMETRY SYNC] RTDB truck {rt_tid} patch returned HTTP {p_trk.status_code}")
                            if fix_obj.get('driver_id'):
                                p_drv = _fb_http_patch(f"{firebase_url}/driver_locations/{fix_obj['driver_id']}.json?{auth_q}", json=patch_payload, timeout=2)
                                if getattr(p_drv, 'status_code', 200) >= 400:
                                    app.logger.warning(f"[TELEMETRY SYNC] RTDB driver {fix_obj['driver_id']} patch returned HTTP {p_drv.status_code}")
                        else:
                            app.logger.info(f"[TELEMETRY SYNC] Truck {rt_tid}: batch capture_time ({fix_obj['capture_time']}) is older than existing live timestamp ({existing_ts}). Live marker NOT overwritten.")
                    except Exception as fb_err:
                        app.logger.warning(f"[TELEMETRY SYNC] Failed to update Firebase for truck {rt_tid}: {fb_err}")
            except Exception as outer_fb_err:
                app.logger.warning(f"[TELEMETRY SYNC] Firebase token/session warning: {outer_fb_err}")

        if app.config.get('TESTING'):
            _sync_fixes_to_rtdb(fixes_for_rtdb, now_ms)
        else:
            _firebase_mirror_executor.submit(_sync_fixes_to_rtdb, fixes_for_rtdb, now_ms)

    return jsonify({
        'success': True,
        'synced_count': saved_count,
        'deduplicated_count': duplicate_count,
        'rejected_count': rejected_count,
        'total_received': len(records)
    })


@app.route('/api/driver/logout', methods=['POST'])
def driver_logout_api():
    """
    Explicit authenticated driver logout:
    1. Validates caller token or session.
    2. Revokes the presented token's jti so stale background services/retries get 401.
    3. Marks DriverLiveState offline (clearing live coordinates, preserving history & route assignments),
       unless a different authenticated session is currently active on another device.
    4. Mirrors offline presence to Firebase RTDB.
    """
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Driver-Token')

    caller = verify_auth_token(token) if token else (db.session.get(User, session.get('user_id')) if session.get('user_id') else None)
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver or admin token required'}), 401

    req_jti = _extract_token_jti(token) if token else None
    now_ms = int(time.time() * 1000)

    if req_jti and db.session.get(RevokedToken, str(req_jti)) is None:
        db.session.add(RevokedToken(jti=str(req_jti), user_id=caller.id, revoked_at=now_ms))

    # Clear cookie session if logout was called with a cookie session
    if session.get('user_id') == caller.id:
        session.clear()

    state = db.session.get(DriverLiveState, caller.id)
    other_session_active = bool(
        state
        and state.status != 'offline'
        and state.active_session_id
        and req_jti
        and state.active_session_id != req_jti
    )

    marked_offline = False
    if not other_session_active:
        eff_truck_id = caller.truck_id if caller.truck_id is not None else (state.truck_id if state else None)
        state = upsert_driver_live_state(
            driver_id=caller.id,
            truck_id=eff_truck_id,
            status='offline',
            location_available=False,
            heartbeat_at=now_ms,
            clear_coords=True,
            commit=False
        )
        state.active_session_id = None
        state.logged_out_at = now_ms
        marked_offline = True

        if eff_truck_id is not None and not (app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False)):
            try:
                id_token = get_firebase_token()
                if id_token:
                    firebase_url = get_firebase_rtdb_url()
                    auth_q = get_firebase_auth_param(id_token)
                    fb_offline = {
                        "status": "offline",
                        "lastUpdated": now_ms,
                        "heartbeatAt": now_ms,
                        "locationAvailable": False,
                        "currentLat": None,
                        "currentLng": None,
                        "lat": None,
                        "lng": None,
                        "speed": None,
                        "heading": None
                    }
                    _fb_http_patch(f"{firebase_url}/trucks/{int(eff_truck_id)}.json?{auth_q}", fb_offline, timeout=3)
                    _fb_http_patch(f"{firebase_url}/driver_locations/{int(caller.id)}.json?{auth_q}", fb_offline, timeout=3)
            except Exception as fb_err:
                app.logger.debug(f"Driver logout Firebase mirror note: {fb_err}")

    db.session.commit()
    return jsonify({
        'success': True,
        'logged_out': True,
        'marked_offline': marked_offline,
        'other_session_active': other_session_active
    })


@app.route('/api/driver/heartbeat', methods=['POST'])
def driver_heartbeat():
    """
    Records authenticated driver online/offline presence, GPS permission/availability state,
    and optional fresh validated coordinates cleanly without fabricating locations.
    """
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Driver-Token')

    req_jti = _extract_token_jti(token) if token else None
    caller = verify_auth_token(token) if token else (db.session.get(User, session.get('user_id')) if session.get('user_id') else None)
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver or admin token required'}), 401

    payload = request.get_json(silent=True) or {}
    req_truck_id = payload.get('truck_id')
    try:
        truck_id_val = int(req_truck_id) if req_truck_id is not None and str(req_truck_id).strip() != '' else caller.truck_id
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid truck_id'}), 400

    driver_id_val = caller.id
    if caller.role != 'ADMIN':
        if caller.truck_id is not None and truck_id_val is not None and int(truck_id_val) != int(caller.truck_id):
            return jsonify({'error': 'Forbidden: Driver is not assigned to this truck'}), 403
        truck_id_val = caller.truck_id
    elif payload.get('driver_id'):
        try:
            driver_id_val = int(payload.get('driver_id'))
        except (ValueError, TypeError):
            driver_id_val = caller.id

    status_in = (payload.get('status') or 'online').strip().lower()
    if status_in not in ('online', 'offline', 'syncing'):
        status_in = 'online'

    req_route_session_id = payload.get('route_session_id')
    now_ms = int(time.time() * 1000)

    existing_live = db.session.get(DriverLiveState, driver_id_val)
    if status_in != 'offline' and existing_live and existing_live.status == 'offline':
        comp_sess = getattr(existing_live, 'completed_route_session_id', None)
        comp_jti = getattr(existing_live, 'completed_token_jti', None)
        comp_at = int(getattr(existing_live, 'route_completed_at', 0) or 0)
        raw_ct_chk = payload.get('capture_time')
        ct_chk = None
        if raw_ct_chk is not None and str(raw_ct_chk).strip() != '':
            ct_chk, ct_chk_ok, _ = normalize_timestamp_ms(raw_ct_chk, now_ms=now_ms, allow_legacy_small_int=True)
            if not ct_chk_ok:
                ct_chk = None
        is_completed_sess_hb = bool(
            (req_route_session_id and comp_sess and str(req_route_session_id) == str(comp_sess))
            or (comp_at > 0 and ct_chk is not None and ct_chk <= comp_at)
            or (comp_at > 0 and not getattr(existing_live, 'active_route_session_id', None) and (not req_jti or (comp_jti and req_jti == comp_jti)))
        )
        if is_completed_sess_hb:
            return jsonify({
                'success': True,
                'route_completed': True,
                'auto_offline': True,
                'state': existing_live.to_dict(now_ms=now_ms)
            })

    loc_available_in = payload.get('location_available')
    gps_perm = payload.get('gps_permission')
    gps_error = payload.get('gps_error')
    lat_in = payload.get('latitude', payload.get('lat'))
    lng_in = payload.get('longitude', payload.get('lng'))
    coords_ok, valid_lat, valid_lng = is_valid_gps_coord(lat_in, lng_in)

    raw_hb_ct = payload.get('capture_time')
    hb_loc_ts = None
    explicit_invalid_ct = False
    if raw_hb_ct is not None and str(raw_hb_ct).strip() != '':
        hb_loc_ts, hb_loc_ok, _ = normalize_timestamp_ms(raw_hb_ct, now_ms=now_ms, allow_legacy_small_int=True)
        if not hb_loc_ok:
            coords_ok = False
            hb_loc_ts = None
            explicit_invalid_ct = True
    elif coords_ok:
        hb_loc_ts = now_ms

    clear_coords = (status_in == 'offline')
    if status_in == 'offline' or explicit_invalid_ct or loc_available_in is False:
        loc_avail_flag = False
    elif coords_ok and hb_loc_ts is not None:
        loc_avail_flag = (max(0, now_ms - hb_loc_ts) <= GPS_FRESHNESS_THRESHOLD_MS)
    elif loc_available_in is not None:
        loc_avail_flag = bool(loc_available_in)
    else:
        loc_avail_flag = None

    state = upsert_driver_live_state(
        driver_id=driver_id_val,
        truck_id=truck_id_val,
        status=status_in,
        location_available=loc_avail_flag,
        gps_permission=gps_perm,
        location_provider=payload.get('provider'),
        last_error=gps_error,
        latitude=valid_lat if coords_ok else None,
        longitude=valid_lng if coords_ok else None,
        accuracy=payload.get('accuracy'),
        speed=payload.get('speed'),
        heading=payload.get('bearing', payload.get('heading')),
        heartbeat_at=now_ms,
        location_at=hb_loc_ts,
        clear_coords=clear_coords,
        commit=False
    )
    if status_in == 'offline':
        if not req_jti or not state.active_session_id or state.active_session_id == req_jti:
            state.active_session_id = None
            state.logged_out_at = now_ms
    elif req_jti:
        state.active_session_id = req_jti
        if state.completed_token_jti and req_jti != state.completed_token_jti:
            # Fresh login token clears prior completed-route lock
            state.completed_route_session_id = None
            state.completed_token_jti = None
            state.route_completed_at = 0
    if req_route_session_id and status_in != 'offline':
        state.active_route_session_id = str(req_route_session_id)[:64]
    db.session.commit()

    # Best-effort Firebase RTDB mirror (uses valid schema fields under Admin token)
    if truck_id_val is not None and not (app.config.get('TESTING') and not app.config.get('ENABLE_RTDB_SYNC_IN_TESTS', False)):
        firebase_url = get_firebase_rtdb_url()
        fb_patch = {
            "status": "offline" if status_in == "offline" else "online",
            "lastUpdated": now_ms,
            "heartbeatAt": now_ms,
            "locationAvailable": bool(state.location_available)
        }
        if gps_perm:
            fb_patch["gpsPermission"] = str(gps_perm)[:24]
        if gps_error and not state.location_available:
            fb_patch["locationError"] = str(gps_error)[:120]
        elif state.location_available:
            fb_patch["locationError"] = None
        if status_in == "offline":
            fb_patch["currentLat"] = None
            fb_patch["currentLng"] = None
            fb_patch["lat"] = None
            fb_patch["lng"] = None
            fb_patch["speed"] = None
            fb_patch["heading"] = None
        elif not state.location_available:
            # Explicit unavailable state clears live active coords unless RTDB already holds a newer fix (checked in _mirror_hb)
            fb_patch["currentLat"] = None
            fb_patch["currentLng"] = None
            fb_patch["lat"] = None
            fb_patch["lng"] = None
            fb_patch["speed"] = None
            fb_patch["heading"] = None
        elif coords_ok:
            s_speed, s_heading, s_acc = _clamp_firebase_telemetry_values(
                payload.get('speed'), payload.get('bearing', payload.get('heading')), payload.get('accuracy')
            )
            fb_patch["currentLat"] = valid_lat
            fb_patch["currentLng"] = valid_lng
            fb_patch["lat"] = valid_lat
            fb_patch["lng"] = valid_lng
            fb_patch["speed"] = s_speed
            fb_patch["heading"] = s_heading
            fb_patch["accuracy"] = s_acc
            fb_patch["gpsTimestamp"] = int(state.location_at or now_ms)
            fb_patch["timestamp"] = int(state.location_at or now_ms)

        def _mirror_hb(tid_v, did_v, patch_obj, ref_now_ms):
            try:
                id_token = get_firebase_token()
                if not id_token:
                    return
                auth_q = get_firebase_auth_param(id_token)
                eff_patch = dict(patch_obj)
                is_offline_patch = (eff_patch.get("status") == "offline")
                incoming_gps_ts = eff_patch.get("gpsTimestamp")
                incoming_hb_ts = int(eff_patch.get("heartbeatAt") or eff_patch.get("lastUpdated") or ref_now_ms)

                # Race protection: never let an async/stale heartbeat overwrite newer GPS coordinates in RTDB
                if not is_offline_patch:
                    try:
                        ex_resp = _fb_http_get(f"{firebase_url}/trucks/{tid_v}.json?{auth_q}", timeout=2)
                        if getattr(ex_resp, 'status_code', None) == 200 and ex_resp.json():
                            fb_cur = ex_resp.json()
                            fb_has_coords, _, _ = is_valid_gps_coord(
                                fb_cur.get('currentLat') if fb_cur.get('currentLat') is not None else fb_cur.get('lat'),
                                fb_cur.get('currentLng') if fb_cur.get('currentLng') is not None else fb_cur.get('lng')
                            )
                            fb_ts_raw = fb_cur.get('gpsTimestamp') or (fb_cur.get('timestamp') if fb_has_coords else None)
                            fb_ts_norm, fb_ts_ok, _ = normalize_timestamp_ms(fb_ts_raw, now_ms=ref_now_ms, allow_legacy_small_int=True)
                            fb_gps_ts = fb_ts_norm if fb_ts_ok else 0

                            if fb_has_coords and fb_gps_ts > 0:
                                err_str = str(eff_patch.get("locationError") or "").lower()
                                perm_denied = str(eff_patch.get("gpsPermission") or "").lower() == "denied"
                                explicit_hw_off = perm_denied or ("disabled" in err_str) or ("denied" in err_str)
                                if incoming_gps_ts is not None:
                                    if int(incoming_gps_ts) < fb_gps_ts:
                                        for gk in ("currentLat", "currentLng", "lat", "lng", "speed", "heading", "accuracy", "gpsTimestamp", "timestamp"):
                                            eff_patch.pop(gk, None)
                                elif not explicit_hw_off and (fb_gps_ts >= incoming_hb_ts or (ref_now_ms - fb_gps_ts) <= GPS_FRESHNESS_THRESHOLD_MS):
                                    # Presence-only / acquiring heartbeat must never erase newer or fresh RTDB coordinates
                                    for gk in ("currentLat", "currentLng", "lat", "lng", "speed", "heading", "locationAvailable", "locationError"):
                                        eff_patch.pop(gk, None)
                    except Exception as race_chk_err:
                        app.logger.debug(f"[HEARTBEAT] RTDB race-check skipped for truck {tid_v}: {race_chk_err}")

                p_trk = _fb_http_patch(f"{firebase_url}/trucks/{tid_v}.json?{auth_q}", json=eff_patch, timeout=2)
                if getattr(p_trk, 'status_code', 200) >= 400:
                    app.logger.warning(f"[HEARTBEAT] RTDB truck {tid_v} mirror failed HTTP {p_trk.status_code}")
                drv_patch = dict(eff_patch)
                drv_patch.pop("lat", None)
                drv_patch.pop("lng", None)
                p_drv = _fb_http_patch(f"{firebase_url}/driver_locations/{did_v}.json?{auth_q}", json=drv_patch, timeout=2)
                if getattr(p_drv, 'status_code', 200) >= 400:
                    app.logger.warning(f"[HEARTBEAT] RTDB driver {did_v} mirror failed HTTP {p_drv.status_code}")
            except Exception as hb_fb_err:
                app.logger.warning(f"[HEARTBEAT] Firebase mirror warning: {hb_fb_err}")

        if app.config.get('TESTING'):
            _mirror_hb(truck_id_val, driver_id_val, fb_patch, now_ms)
        else:
            _firebase_mirror_executor.submit(_mirror_hb, truck_id_val, driver_id_val, fb_patch, now_ms)

    return jsonify({'success': True, 'state': state.to_dict()})


@app.route('/api/truck_telemetry/<int:truck_id>', methods=['GET'])
def get_truck_telemetry(truck_id):
    """
    Returns recent telemetry breadcrumb points for a given truck.
    Used by Admin Live Tracking dashboard for route trails and audit history.
    """
    caller = get_authenticated_identity()
    if not caller or not getattr(caller, 'is_active', True):
        return jsonify({'error': 'Unauthorized: Valid active driver or admin token required'}), 401

    if caller.role != 'ADMIN':
        if not caller.truck_id or int(caller.truck_id) != int(truck_id):
            return jsonify({'error': 'Forbidden: Access limited to assigned truck'}), 403
    elif not getattr(caller, 'is_superadmin', False):
        if not (user_has_permission(caller, 'tracking.view_map') or 
                user_has_permission(caller, 'tracking.view_trucks') or 
                user_has_permission(caller, 'tracking.view_details') or 
                user_has_permission(caller, 'routes.view')):
            return jsonify({'error': 'Forbidden: You do not have permission to view truck telemetry'}), 403

    try:
        limit = max(1, min(int(request.args.get('limit', 200)), 1000))
    except (ValueError, TypeError):
        limit = 200
    since_ts = request.args.get('since', type=int)

    query = TruckTelemetryHistory.query.filter_by(truck_id=truck_id)
    if since_ts:
        query = query.filter(TruckTelemetryHistory.capture_time >= since_ts)
    
    records = query.order_by(TruckTelemetryHistory.capture_time.desc()).limit(limit).all()
    records.reverse()

    return jsonify({
        'success': True,
        'truck_id': truck_id,
        'count': len(records),
        'telemetry': [r.to_dict() for r in records]
    })


@app.route('/api/driver_finish_route', methods=['POST'])
def driver_finish_route():
    data = request.get_json(silent=True) or {}
    truck_id = data.get('truck_id')
    driver_id = data.get('driver_id')
    
    auth_header = request.headers.get('Authorization', '')
    token = None
    if auth_header.startswith('Bearer '):
        token = auth_header[7:].strip()
    token = token or request.headers.get('X-Driver-Token')
    
    driver = None
    if token:
        driver = verify_auth_token(token)
    elif session.get('user_id'):
        driver = db.session.get(User, session.get('user_id'))
            
    if not driver:
        return jsonify({'error': 'Unauthorized: Valid driver credentials required'}), 401

    if driver.role != 'ADMIN' and truck_id and driver.truck_id and int(driver.truck_id) != int(truck_id):
        return jsonify({'error': 'Forbidden: Driver is not assigned to this truck'}), 403
        
    if driver:
        eff_truck_id = driver.truck_id or truck_id
        # Guard: sync latest stop statuses from Firebase and refuse to wipe a route that still has pending actionable stops
        if eff_truck_id:
            try:
                sync_firebase_to_sql()
            except Exception:
                try:
                    db.session.rollback()
                except Exception:
                    pass
            try:
                truck_stops = Customer.query.filter(
                    Customer.truck_id == int(eff_truck_id),
                    Customer.id > -1000
                ).all()
                pending_actionable = [
                    c for c in truck_stops
                    if (c.status or 'PENDING') == 'PENDING'
                    and not (c.confirmation == 'CANCELLED' and not getattr(c, 'deliver_bag', False))
                ]
                if len(pending_actionable) > 0:
                    return jsonify({
                        'success': False,
                        'error': f'Route still has {len(pending_actionable)} pending stops'
                    }), 400
            except Exception as guard_e:
                print("driver_finish_route guard check error:", guard_e)

        req_jti_fin = _extract_token_jti(token) if token else None
        _finalize_completed_driver_route(driver, int(eff_truck_id) if eff_truck_id else None, req_jti=req_jti_fin, clear_active_pointer=True)
        return jsonify({'success': True, 'route_completed': True})
    return jsonify({'error': 'Driver not found'}), 404

@app.route('/api/delete_template/<int:t_id>', methods=['DELETE'])
@permission_required('templates.delete')
def delete_template(t_id):
    t = db.session.get(SavedTemplate, t_id)
    if t:
        ref_assign = DriverRouteAssignment.query.filter(
            DriverRouteAssignment.snapshot_template_id == t.id
        ).first()
        if ref_assign:
            return jsonify({
                'success': False,
                'error': 'Cannot delete route snapshot referenced by an existing driver assignment or route history.'
            }), 409
        User.query.filter_by(assigned_template_id=t_id).update({'assigned_template_id': None})
        db.session.delete(t)
        db.session.commit()
    return jsonify({'success': True})

@app.route('/api/deploy_template/<int:t_id>', methods=['POST'])
@any_permission_required('templates.deploy', 'routes.deploy')
def deploy_template(t_id):
    mode = request.args.get('mode', 'deploy')
    caller = get_authenticated_identity()
    deployed_by = (getattr(caller, 'username', None) or getattr(caller, 'name', None) or 'admin') if caller else 'admin'

    with assignment_sync_lock:
        t = db.session.get(SavedTemplate, t_id)
        if not t:
            return jsonify({'error': 'Template not found'}), 404

        import json
        meta_dict = json.loads(t.metadata_json or '{}')
        cust_list = json.loads(t.customers_json or '[]')

        # Protect trucks that are currently assigned to active drivers
        protected_trucks = get_active_assigned_trucks()
        PROTECTED_METADATA_KEYS = {
            'pending_rtdb_sync', 'initial_templates_seeded',
            'migration_in_progress', 'unassigned_routes'
        }

        if mode == 'deploy':
            # Sync latest stop statuses from Firebase so finished routes are not falsely kept as protected
            try:
                sync_firebase_to_sql(force=True)
            except Exception as sync_err:
                try:
                    db.session.rollback()
                except Exception:
                    pass
                app.logger.debug(f"Pre-deploy Firebase sync skipped: {sync_err}")

            # Recompute genuinely active driver trucks after Firebase sync;
            # existing driver assignments stay intact and NEVER block admin from deploying a new template.
            protected_trucks = get_active_assigned_trucks()

        # Acquire a cross-process write lock on SQLite before mutating/allocating Customer IDs
        if db.engine.dialect.name == 'sqlite':
            import time as _time
            from sqlalchemy import text as _sa_text
            for _attempt in range(8):
                try:
                    db.session.commit()
                    db.session.execute(_sa_text("BEGIN IMMEDIATE"))
                    t = db.session.get(SavedTemplate, t_id)
                    if not t:
                        db.session.rollback()
                        return jsonify({'error': 'Template not found'}), 404
                    break
                except Exception as _lock_err:
                    db.session.rollback()
                    if 'locked' in str(_lock_err).lower() and _attempt < 7:
                        _time.sleep(0.1 * (_attempt + 1))
                        continue
                    raise

        if mode == 'deploy':
            # Deactivate all prior active deployments without deleting historical records
            now_utc = datetime.datetime.now(datetime.timezone.utc)
            prior_active = RouteDeployment.query.filter_by(status='ACTIVE').all()
            for dep in prior_active:
                dep.status = 'DEACTIVATED'
                dep.deactivated_at = now_utc

            # Detach finished/unprotected driver template pointers so get_assigned_routes does not self-heal
            # old completed stops, while leaving genuinely active drivers (in protected_trucks) completely intact.
            if protected_trucks:
                User.query.filter(
                    User.role == 'DRIVER',
                    User.assigned_template_id.isnot(None),
                    db.or_(User.truck_id.is_(None), ~User.truck_id.in_(list(protected_trucks)))
                ).update({User.assigned_template_id: None}, synchronize_session=False)
                Customer.query.filter(
                    db.or_(Customer.truck_id.is_(None), ~Customer.truck_id.in_(list(protected_trucks)))
                ).delete(synchronize_session=False)
            else:
                User.query.filter(
                    User.role == 'DRIVER',
                    User.assigned_template_id.isnot(None)
                ).update({User.assigned_template_id: None}, synchronize_session=False)
                Customer.query.delete(synchronize_session=False)
        else:
            # Edit mode clears unassigned workspace draft stops and any unprotected stops
            if protected_trucks:
                Customer.query.filter(
                    db.or_(Customer.truck_id.is_(None), ~Customer.truck_id.in_(list(protected_trucks)))
                ).delete(synchronize_session=False)
            else:
                Customer.query.delete(synchronize_session=False)

        Metadata.query.filter(Metadata.key.notin_(PROTECTED_METADATA_KEYS)).delete(synchronize_session=False)
        db.session.flush()

        # Preserve distinct sub-route slots in template as unassigned route groups WITHOUT assigning any truck_id
        orig_slots = []
        for c in cust_list:
            slot = c.get('truck_id') if c.get('truck_id') is not None else 1
            try:
                slot_int = int(slot)
            except Exception:
                slot_int = 1
            if slot_int not in orig_slots:
                orig_slots.append(slot_int)
        if not orig_slots:
            orig_slots = [1]

        # Isolate the Admin Route Dashboard workspace strictly to the newly deployed template;
        # active driver trucks remain protected in SQLite/DriverRouteAssignment without leaking into /api/data.
        workspace_trucks = []

        for k, v in meta_dict.items():
            if k not in ['is_from_template', 'current_template_id', 'current_template_name', 'workspace_truck_ids', 'unassigned_routes'] and k not in PROTECTED_METADATA_KEYS:
                v_str = json.dumps(v) if isinstance(v, (dict, list)) else (str(v) if v is not None else None)
                row = Metadata.query.filter_by(key=k).first()
                if row:
                    row.value = v_str
                else:
                    db.session.add(Metadata(key=k, value=v_str))

        tmpl_starts = ['23.0225, 72.5714']
        tmpl_ends = ['23.0225, 72.5714']
        try:
            if meta_dict.get('start_coords'):
                tmpl_starts = json.loads(meta_dict['start_coords']) or tmpl_starts
            elif meta_dict.get('start_coord'):
                tmpl_starts = [meta_dict['start_coord']]
        except Exception:
            pass
        try:
            if meta_dict.get('end_coords'):
                tmpl_ends = json.loads(meta_dict['end_coords']) or tmpl_ends
            elif meta_dict.get('end_coord'):
                tmpl_ends = [meta_dict['end_coord']]
        except Exception:
            pass

        is_template_val = 'true' if mode == 'deploy' else 'false'
        for k_exp, v_exp in [
            ('is_from_template', is_template_val),
            ('current_template_id', str(t.id)),
            ('current_template_name', str(t.name)),
            ('workspace_truck_ids', json.dumps(workspace_trucks))
        ]:
            row = Metadata.query.filter_by(key=k_exp).first()
            if row:
                row.value = v_exp
            else:
                db.session.add(Metadata(key=k_exp, value=v_exp))

        new_ua_entries = []
        route_keys = []
        for s_idx, slot in enumerate(orig_slots):
            r_key = f"unassigned_{t.id}_{slot}"
            route_keys.append(r_key)
            s_c = tmpl_starts[min(s_idx, len(tmpl_starts) - 1)]
            e_c = tmpl_ends[min(s_idx, len(tmpl_ends) - 1)]
            suffix = f" (Section {s_idx + 1})" if len(orig_slots) > 1 else ""
            new_ua_entries.append({
                'route_key': r_key,
                'template_id': t.id,
                'template_name': f"{t.name}{suffix}",
                'start_coord': s_c,
                'end_coord': e_c,
                'distance_m': 0,
                'duration_s': 0
            })

        # Single-active-deployment: never append previous template's unassigned routes
        combined_ua = new_ua_entries
        ua_row = Metadata.query.filter_by(key='unassigned_routes').first()
        if ua_row:
            ua_row.value = json.dumps(combined_ua)
        else:
            db.session.add(Metadata(key='unassigned_routes', value=json.dumps(combined_ua)))

        existing_ids = set(r[0] for r in db.session.query(Customer.id).all())
        existing_master_ids = set(r[0] for r in db.session.query(MasterCustomer.id).all())
        max_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
        if max_id < 0:
            max_id = 0
        max_id_tracker = [max_id]

        for idx, c in enumerate(cust_list):
            orig_slot = c.get('truck_id') if c.get('truck_id') is not None else 1
            try:
                orig_slot_int = int(orig_slot)
            except Exception:
                orig_slot_int = 1
            r_key = f"unassigned_{t.id}_{orig_slot_int}"
            try:
                raw_id = int(c.get('id') or 0)
            except (ValueError, TypeError):
                raw_id = 0
            c_name = c.get('name') or 'Customer'
            is_depot = (raw_id <= -1000 or c_name == 'End Location / Depot')

            master_cid = c.get('master_customer_id')
            if not is_depot and master_cid is not None:
                try:
                    master_cid = int(master_cid)
                except (ValueError, TypeError):
                    master_cid = None
            elif is_depot:
                master_cid = None

            stop_seq = c.get('stop_number')
            if stop_seq is None:
                stop_seq = idx + 1

            cust_kwargs = dict(
                name=c_name, phone=c.get('phone'), address=c.get('address'),
                location_url=c.get('location_url'),
                google_maps_url=c.get('google_maps_url'),
                lat=c.get('lat'), lng=c.get('lng'),
                status='PENDING', truck_id=None, deployed_route_key=r_key, stop_number=stop_seq,
                confirmation=c.get('confirmation', 'NOT_CONFIRMED'),
                deliver_bag=bool(c.get('deliver_bag', False)),
                customer_status=c.get('customer_status', 'ACTIVE'),
                geocode_quality=c.get('geocode_quality', 'UNKNOWN'),
                coord_source=c.get('coord_source', 'UNKNOWN'),
                is_manually_corrected=c.get('is_manually_corrected', False),
                master_customer_id=master_cid
            )

            if is_depot:
                cand = -(1000 + int(t.id) * 10 + orig_slot_int)
                while cand in existing_ids:
                    cand -= 1
                existing_ids.add(cand)
                cust_kwargs['id'] = cand
            else:
                is_master_id_clone = (
                    master_cid is not None
                    and raw_id == master_cid
                    and master_cid in existing_master_ids
                )
                if raw_id > 0 and raw_id not in existing_ids and not is_master_id_clone:
                    cid = raw_id
                    if cid > max_id_tracker[0]:
                        max_id_tracker[0] = cid
                else:
                    max_id_tracker[0] += 1
                    while max_id_tracker[0] in existing_ids:
                        max_id_tracker[0] += 1
                    cid = max_id_tracker[0]
                existing_ids.add(cid)
                cust_kwargs['id'] = cid

            new_cust = Customer(**cust_kwargs)
            db.session.add(new_cust)

        new_deployment = None
        if mode == 'deploy':
            new_deployment = RouteDeployment(
                template_id=t.id,
                template_name=t.name,
                status='ACTIVE',
                route_keys_json=json.dumps(route_keys),
                deployed_by=deployed_by
            )
            db.session.add(new_deployment)

        try:
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Database error during deploy: {str(e)}'}), 500

        # Clean only stale unprotected routes in Firebase; NEVER publish unassigned routes or fake trucks to Firebase RTDB
        if mode == 'deploy':
            try:
                import requests
                firebase_url = get_firebase_rtdb_url()
                id_token = get_firebase_token()
                if id_token:
                    routes_res = requests.get(f"{firebase_url}/routes.json?{get_firebase_auth_param(id_token)}", timeout=4)
                    if routes_res.status_code == 200 and routes_res.json():
                        routes_data = routes_res.json()
                        routes_items = routes_data.items() if isinstance(routes_data, dict) else enumerate(routes_data) if isinstance(routes_data, list) else []
                        for rid, val in routes_items:
                            if val is not None:
                                try:
                                    tid_num = int(str(rid).replace('route_', ''))
                                    if tid_num in protected_trucks:
                                        continue
                                except Exception:
                                    pass
                                requests.delete(f"{firebase_url}/routes/{rid}.json?{get_firebase_auth_param(id_token)}", timeout=4)
            except Exception as e:
                print("Deploy Firebase cleanup note:", e)

        recompute_route_metrics()
        return jsonify({
            'success': True,
            'unassigned': True,
            'template_id': t.id,
            'template_name': t.name,
            'deployment_id': new_deployment.id if new_deployment else None,
            'route_keys': route_keys
        })

# ============================================================================
# MASTER CUSTOMER LIST & DIRECT SAVED TEMPLATE INTEGRATION ENDPOINTS
# ============================================================================

@app.route('/api/master_customers', methods=['GET'])
@permission_required('customers.view')
def get_master_customers():
    q = request.args.get('q', '').strip()
    status_filter = request.args.get('status', 'ACTIVE').strip().upper()
    try:
        page = max(int(request.args.get('page', 1)), 1)
        limit = min(max(int(request.args.get('limit', 50)), 1), 1000)
    except (ValueError, TypeError):
        page = 1
        limit = 50

    query = MasterCustomer.query
    if status_filter == 'ACTIVE':
        query = query.filter(
            db.or_(
                db.func.upper(db.func.trim(MasterCustomer.customer_status)) == 'ACTIVE',
                MasterCustomer.customer_status.is_(None),
                db.func.trim(MasterCustomer.customer_status) == ''
            )
        )
    elif status_filter == 'ARCHIVED':
        query = query.filter(db.func.upper(db.func.trim(MasterCustomer.customer_status)) == 'ARCHIVED')

    if q:
        search_term = f"%{q}%"
        query = query.filter(
            db.or_(
                MasterCustomer.name.ilike(search_term),
                MasterCustomer.address.ilike(search_term),
                MasterCustomer.phone.ilike(search_term)
            )
        )

    total = query.count()
    total_pages = max(1, (total + limit - 1) // limit)
    customers = query.order_by(MasterCustomer.id.desc()).offset((page - 1) * limit).limit(limit).all()

    import collections, json
    cust_templates_map = collections.defaultdict(list)
    try:
        master_templates = SavedTemplate.query.filter(
            (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance == None)
        ).all()
        for tmpl in master_templates:
            try:
                t_custs = json.loads(tmpl.customers_json or '[]')
                for c in t_custs:
                    if not isinstance(c, dict):
                        continue
                    raw_cid = c.get('master_customer_id')
                    if raw_cid is None:
                        raw_cid = c.get('id')
                    if raw_cid is None:
                        continue
                    try:
                        cid_int = int(raw_cid)
                    except (ValueError, TypeError):
                        continue
                    if cid_int > 0 and tmpl.name not in cust_templates_map[cid_int]:
                        cust_templates_map[cid_int].append(tmpl.name)
            except Exception:
                pass
    except Exception:
        pass

    res = [c.to_dict(templates=cust_templates_map.get(c.id, [])) for c in customers]
    return jsonify({
        'success': True,
        'customers': res,
        'total': total,
        'total_pages': total_pages,
        'page': page,
        'limit': limit
    })


@app.route('/api/master_customers/export', methods=['GET'])
@permission_required('customers.view')
def export_master_customers():
    """Export complete matching Master Customer dataset across all pages as Excel (.xlsx) or CSV (.csv)."""
    import collections
    import csv
    import io
    import json

    fmt = (request.args.get('format') or 'excel').strip().lower()
    if fmt in ('xlsx', 'excel'):
        fmt = 'excel'
    elif fmt == 'csv':
        fmt = 'csv'
    else:
        return jsonify({'success': False, 'error': 'Invalid export format. Use excel or csv.'}), 400

    status_filter = (request.args.get('status') or 'ACTIVE').strip().upper()
    if status_filter not in ('ACTIVE', 'ARCHIVED', 'ALL'):
        return jsonify({'success': False, 'error': 'Invalid status filter. Use ACTIVE, ARCHIVED, or ALL.'}), 400

    q = (request.args.get('q') or '').strip()

    query = MasterCustomer.query
    if status_filter == 'ACTIVE':
        query = query.filter(
            db.or_(
                db.func.upper(db.func.trim(MasterCustomer.customer_status)) == 'ACTIVE',
                MasterCustomer.customer_status.is_(None),
                db.func.trim(MasterCustomer.customer_status) == ''
            )
        )
    elif status_filter == 'ARCHIVED':
        query = query.filter(db.func.upper(db.func.trim(MasterCustomer.customer_status)) == 'ARCHIVED')

    if q:
        search_term = f"%{q}%"
        query = query.filter(
            db.or_(
                MasterCustomer.name.ilike(search_term),
                MasterCustomer.address.ilike(search_term),
                MasterCustomer.phone.ilike(search_term)
            )
        )

    customers = query.order_by(MasterCustomer.id.asc()).all()

    cust_templates_map = collections.defaultdict(list)
    try:
        master_templates = SavedTemplate.query.filter(
            (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance == None)
        ).order_by(SavedTemplate.id.asc()).all()
        for tmpl in master_templates:
            try:
                t_custs = json.loads(tmpl.customers_json or '[]')
                for c in t_custs:
                    if not isinstance(c, dict):
                        continue
                    raw_cid = c.get('master_customer_id')
                    if raw_cid is None:
                        raw_cid = c.get('id')
                    if raw_cid is None:
                        continue
                    try:
                        cid_int = int(raw_cid)
                    except (ValueError, TypeError):
                        continue
                    if cid_int > 0 and tmpl.name not in cust_templates_map[cid_int]:
                        cust_templates_map[cid_int].append(tmpl.name)
            except Exception:
                pass
    except Exception:
        pass

    headers = [
        'ID', 'Name', 'Phone', 'Address', 'Google Maps URL',
        'Latitude', 'Longitude', 'Deliver Bag', 'Status',
        'Saved Routes', 'Geocode Quality', 'Coord Source', 'Created At'
    ]
    date_tag = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%d')

    def _build_export_row(mc):
        t_names = ', '.join(cust_templates_map.get(mc.id, []))
        return [
            mc.id,
            sanitize_formula_injection(mc.name or ''),
            sanitize_formula_injection(mc.phone or ''),
            sanitize_formula_injection(mc.address or ''),
            sanitize_formula_injection(mc.google_maps_url or mc.location_url or ''),
            mc.lat if mc.lat is not None else '',
            mc.lng if mc.lng is not None else '',
            'Yes' if mc.deliver_bag else 'No',
            sanitize_formula_injection(mc.customer_status or 'ACTIVE'),
            sanitize_formula_injection(t_names),
            sanitize_formula_injection(mc.geocode_quality or ''),
            sanitize_formula_injection(mc.coord_source or ''),
            mc.created_at.strftime('%Y-%m-%d %H:%M:%S') if mc.created_at else ''
        ]

    if fmt == 'csv':
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        for mc in customers:
            writer.writerow(_build_export_row(mc))
        csv_bytes = ('\ufeff' + output.getvalue()).encode('utf-8')
        resp = make_response(csv_bytes)
        resp.headers['Content-Type'] = 'text/csv; charset=utf-8'
        resp.headers['Content-Disposition'] = f'attachment; filename="TrashTrekyx_Master_Customers_{date_tag}.csv"'
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Master Customers'
    ws.append(headers)
    header_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
    header_font = Font(color='FFFFFF', bold=True)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
    ws.freeze_panes = 'A2'

    for mc in customers:
        ws.append(_build_export_row(mc))

    for col_cells in ws.columns:
        max_len = 0
        col_letter = col_cells[0].column_letter
        for c in col_cells[:200]:
            v = str(c.value or '')
            if len(v) > max_len:
                max_len = len(v)
        ws.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 50)

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    resp = make_response(bio.getvalue())
    resp.headers['Content-Type'] = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    resp.headers['Content-Disposition'] = f'attachment; filename="TrashTrekyx_Master_Customers_{date_tag}.xlsx"'
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/master_customers', methods=['POST'])
@permission_required('customers.create')
def add_master_customer():
    data = request.get_json(silent=True) or {}
    name = data.get('name')
    address = data.get('address')
    phone = data.get('phone')
    maps_url = data.get('google_maps_url') or data.get('location_url')
    deliver_bag = bool(data.get('deliver_bag', False))

    is_name_ok, name_res = validate_customer_name(name)
    if not is_name_ok:
        return jsonify({'success': False, 'error': name_res}), 400

    is_addr_ok, addr_res = validate_customer_address(address)
    if not is_addr_ok:
        return jsonify({'success': False, 'error': addr_res}), 400

    is_phone_ok, phone_res = validate_phone_number(phone)
    if not is_phone_ok:
        return jsonify({'success': False, 'error': phone_res}), 400

    is_url_ok, url_res = validate_google_maps_url(maps_url)
    if not is_url_ok:
        return jsonify({'success': False, 'error': url_res}), 400

    lat = data.get('lat')
    lng = data.get('lng')
    is_coords_ok, lat_f, lng_f, coord_err = validate_coordinates(lat, lng)
    if not is_coords_ok:
        return jsonify({'success': False, 'error': coord_err}), 400

    coord_source = 'MANUAL' if (lat_f is not None and lng_f is not None) else 'UNKNOWN'
    geocode_quality = 'EXACT' if (lat_f is not None and lng_f is not None) else 'UNKNOWN'
    if lat_f is None or lng_f is None:
        c_lat, c_lng = _extract_or_resolve_gmaps_coords(url_res)
        if c_lat is not None and c_lng is not None:
            lat_f, lng_f = c_lat, c_lng
            coord_source = 'MAPS_URL'
            geocode_quality = 'EXACT'

    existing = MasterCustomer.query.filter(
        MasterCustomer.customer_status != 'ARCHIVED',
        db.func.lower(MasterCustomer.name) == name_res.lower(),
        db.func.lower(MasterCustomer.address) == addr_res.lower()
    ).first()
    if existing:
        return jsonify({'success': False, 'error': 'Customer with this name and address already exists.'}), 409

    max_master_id = db.session.query(db.func.max(MasterCustomer.id)).scalar() or 0
    max_cust_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
    new_id = max(max_master_id, max_cust_id, 0) + 1

    new_cust = MasterCustomer(
        id=new_id,
        name=name_res,
        address=addr_res,
        phone=phone_res,
        location_url=url_res,
        google_maps_url=url_res,
        lat=lat_f,
        lng=lng_f,
        deliver_bag=deliver_bag,
        customer_status='ACTIVE',
        geocode_quality=geocode_quality,
        coord_source=coord_source,
        is_manually_corrected=(lat_f is not None and lng_f is not None)
    )
    db.session.add(new_cust)
    db.session.commit()

    return jsonify({'success': True, 'customer': new_cust.to_dict()}), 201


@app.route('/api/master_customers/<int:cust_id>', methods=['GET'])
@permission_required('customers.view')
def get_master_customer(cust_id):
    cust = db.session.get(MasterCustomer, cust_id)
    if not cust:
        return jsonify({'success': False, 'error': 'Customer not found'}), 404
    return jsonify({'success': True, 'customer': cust.to_dict()})


@app.route('/api/master_customers/<int:cust_id>', methods=['PUT'])
@permission_required('customers.edit')
def update_master_customer(cust_id):
    cust = db.session.get(MasterCustomer, cust_id)
    if not cust:
        return jsonify({'success': False, 'error': 'Customer not found'}), 404

    data = request.get_json(silent=True) or {}

    new_name = cust.name
    if 'name' in data:
        is_name_ok, name_res = validate_customer_name(data.get('name'))
        if not is_name_ok:
            return jsonify({'success': False, 'error': name_res}), 400
        new_name = name_res

    new_address = cust.address
    if 'address' in data:
        is_addr_ok, addr_res = validate_customer_address(data.get('address'))
        if not is_addr_ok:
            return jsonify({'success': False, 'error': addr_res}), 400
        new_address = addr_res

    new_phone = cust.phone
    if 'phone' in data:
        raw_p = data.get('phone')
        is_phone_ok, phone_res = validate_phone_number(raw_p)
        if not is_phone_ok:
            return jsonify({'success': False, 'error': phone_res}), 400
        new_phone = phone_res

    new_maps_url = cust.google_maps_url or cust.location_url
    if 'google_maps_url' in data or 'location_url' in data:
        raw_u = data.get('google_maps_url') or data.get('location_url')
        is_url_ok, url_res = validate_google_maps_url(raw_u)
        if not is_url_ok:
            return jsonify({'success': False, 'error': url_res}), 400
        new_maps_url = url_res

    # Coordinates update (preserve existing if not provided)
    if 'lat' in data or 'lng' in data:
        lat_in = data.get('lat') if 'lat' in data else cust.lat
        lng_in = data.get('lng') if 'lng' in data else cust.lng
        is_coords_ok, lat_f, lng_f, coord_err = validate_coordinates(lat_in, lng_in)
        if not is_coords_ok:
            return jsonify({'success': False, 'error': coord_err}), 400
        cust.lat = lat_f
        cust.lng = lng_f
        if lat_f is not None and lng_f is not None:
            cust.is_manually_corrected = True
            cust.geocode_quality = 'EXACT'
            cust.coord_source = 'MANUAL'
    if new_maps_url and (cust.lat is None or cust.lng is None):
        c_lat, c_lng = _extract_or_resolve_gmaps_coords(new_maps_url)
        if c_lat is not None and c_lng is not None:
            cust.lat = c_lat
            cust.lng = c_lng
            cust.geocode_quality = 'EXACT'
            cust.coord_source = 'MAPS_URL'

    existing = MasterCustomer.query.filter(
        MasterCustomer.id != cust_id,
        MasterCustomer.customer_status != 'ARCHIVED',
        db.func.lower(MasterCustomer.name) == new_name.lower(),
        db.func.lower(MasterCustomer.address) == new_address.lower()
    ).first()
    if existing:
        return jsonify({'success': False, 'error': 'Another customer with this name and address already exists.'}), 409

    old_name = cust.name or ''
    old_address = cust.address or ''
    cust.name = new_name
    cust.address = new_address
    cust.phone = new_phone
    cust.google_maps_url = new_maps_url
    cust.location_url = new_maps_url

    if ('lat' not in data and 'lng' not in data) and new_address.strip().lower() != old_address.strip().lower():
        try:
            g_lat, g_lng = geocode_address_robust(new_address)
            if g_lat is not None and g_lng is not None:
                cust.lat = g_lat
                cust.lng = g_lng
                cust.geocode_quality = 'GEOCODE'
                cust.coord_source = 'GEOCODE'
        except Exception:
            pass

    if 'deliver_bag' in data:
        cust.deliver_bag = bool(data.get('deliver_bag'))
    if 'customer_status' in data and data.get('customer_status') in ['ACTIVE', 'ARCHIVED']:
        cust.customer_status = data.get('customer_status')

    try:
        synced_templates = _sync_master_customer_to_saved_templates(
            cust, expected_name=old_name, expected_address=old_address
        )
        db.session.commit()
    except Exception as sync_err:
        db.session.rollback()
        return jsonify({'success': False, 'error': f'Failed to synchronize master customer: {str(sync_err)}'}), 500

    return jsonify({'success': True, 'customer': cust.to_dict(), 'synced_templates': synced_templates})


def _sync_master_customer_to_saved_templates(cust, expected_name=None, expected_address=None):
    """
    Propagate updated MasterCustomer profile fields to all linked non-assigned SavedTemplates
    matching strictly on master_customer_id and pre-edit stop identity, preserving sequence,
    truck assignments, and snapshots without overwriting collided stops.
    """
    import json as _json
    import re as _re

    def _norm_sync_name(val):
        return _re.sub(r'\s+', ' ', (val or '').strip().lower()).strip(' ,;:-')

    exp_n = _norm_sync_name(expected_name) if expected_name is not None else None
    exp_a = normalize_address_for_dedup(expected_address) if expected_address is not None else None

    templates = SavedTemplate.query.filter(
        (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance.is_(None))
    ).all()
    synced_count = 0
    for tpl in templates:
        try:
            custs = _json.loads(tpl.customers_json or '[]')
        except Exception:
            continue
        if not isinstance(custs, list):
            continue
        changed = False
        for stop in custs:
            if not isinstance(stop, dict):
                continue
            mcid = stop.get('master_customer_id')
            if mcid is not None and str(mcid) == str(cust.id):
                if exp_n is not None:
                    stop_n = _norm_sync_name(stop.get('name'))
                    if exp_n and stop_n and stop_n != exp_n:
                        continue
                if exp_a is not None:
                    stop_a = normalize_address_for_dedup(stop.get('address') or '')
                    if exp_a and stop_a and stop_a != exp_a:
                        continue
                stop['name'] = cust.name
                stop['address'] = cust.address or ''
                stop['phone'] = cust.phone or ''
                maps_u = cust.google_maps_url or cust.location_url or ''
                stop['location_url'] = maps_u
                stop['google_maps_url'] = maps_u
                stop['lat'] = cust.lat
                stop['lng'] = cust.lng
                stop['deliver_bag'] = bool(cust.deliver_bag)
                stop['customer_status'] = cust.customer_status or 'ACTIVE'
                stop['geocode_quality'] = cust.geocode_quality or 'UNKNOWN'
                stop['coord_source'] = cust.coord_source or 'UNKNOWN'
                stop['is_manually_corrected'] = bool(cust.is_manually_corrected)
                changed = True
        if changed:
            tpl.customers_json = _json.dumps(custs)
            synced_count += 1
    return synced_count


_STABLE_DAY_COLORS = {
    'monday': '#0891b2',
    'tuesday': '#2563eb',
    'wednesday': '#16a34a',
    'thursday': '#ea580c',
    'friday': '#9333ea',
    'saturday': '#ca8a04',
    'sunday': '#db2777',
}
_FALLBACK_ROUTE_PALETTE = ['#2563eb', '#16a34a', '#ea580c', '#9333ea', '#0891b2', '#ca8a04', '#db2777', '#4f46e5', '#0d9488']
_UNASSIGNED_CUSTOMER_COLOR = '#dc2626'


def _get_stable_route_color(template_id, template_name):
    name_l = str(template_name or '').strip().lower()
    for day_key, col in _STABLE_DAY_COLORS.items():
        if day_key in name_l:
            return col
    return _FALLBACK_ROUTE_PALETTE[int(template_id or 0) % len(_FALLBACK_ROUTE_PALETTE)]


@app.route('/api/master_customers/map_data', methods=['GET'])
@permission_required('customers.view')
def get_master_customers_map_data():
    """Return MasterCustomer coordinates and deterministic SavedTemplate membership colors in a single pass."""
    import json as _json
    q_str = (request.args.get('q') or '').strip().lower()

    customers = MasterCustomer.query.filter(
        db.or_(
            db.func.upper(db.func.trim(MasterCustomer.customer_status)) == 'ACTIVE',
            MasterCustomer.customer_status.is_(None),
            db.func.trim(MasterCustomer.customer_status) == ''
        )
    ).order_by(MasterCustomer.name.asc()).all()

    templates = SavedTemplate.query.filter(
        (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance.is_(None))
    ).order_by(SavedTemplate.id.asc()).all()

    # Build deterministic template metadata & master_customer_id -> [templates] map in one pass
    tpl_meta = {}
    membership_by_mcid = {}
    for tpl in templates:
        t_color = _get_stable_route_color(tpl.id, tpl.name)
        tpl_meta[tpl.id] = {
            'id': tpl.id,
            'name': tpl.name,
            'color': t_color,
            'count': 0
        }
        try:
            stops = _json.loads(tpl.customers_json or '[]')
        except Exception:
            stops = []
        seen_in_tpl = set()
        for s in stops:
            if not isinstance(s, dict):
                continue
            mcid = s.get('master_customer_id')
            if mcid is None:
                continue
            try:
                mcid_int = int(mcid)
            except (ValueError, TypeError):
                continue
            if mcid_int in seen_in_tpl:
                continue
            seen_in_tpl.add(mcid_int)
            membership_by_mcid.setdefault(mcid_int, []).append({
                'id': tpl.id,
                'name': tpl.name,
                'color': t_color
            })

    cust_items = []
    missing_coords_count = 0
    unassigned_count = 0
    multi_template_count = 0

    for c in customers:
        if q_str:
            hay = f"{c.name or ''} {c.address or ''} {c.phone or ''}".lower()
            if q_str not in hay:
                continue
        memberships = membership_by_mcid.get(c.id, [])
        for m in memberships:
            if m['id'] in tpl_meta:
                tpl_meta[m['id']]['count'] += 1

        has_coords = (c.lat is not None and c.lng is not None and is_valid_gps_coord(c.lat, c.lng)[0])
        if not has_coords:
            missing_coords_count += 1
        if not memberships:
            unassigned_count += 1
        if len(memberships) > 1:
            multi_template_count += 1

        cust_items.append({
            'id': c.id,
            'name': c.name,
            'address': c.address or '',
            'phone': c.phone or '',
            'lat': c.lat if has_coords else None,
            'lng': c.lng if has_coords else None,
            'has_coords': has_coords,
            'templates': memberships,
            'template_ids': [m['id'] for m in memberships],
            'template_names': [m['name'] for m in memberships],
            'is_assigned': len(memberships) > 0,
            'is_multi_template': len(memberships) > 1,
            'primary_color': memberships[0]['color'] if memberships else _UNASSIGNED_CUSTOMER_COLOR,
            'colors': [m['color'] for m in memberships] if memberships else [_UNASSIGNED_CUSTOMER_COLOR]
        })

    return jsonify({
        'success': True,
        'customers': cust_items,
        'templates': list(tpl_meta.values()),
        'unassigned_color': _UNASSIGNED_CUSTOMER_COLOR,
        'unassigned_count': unassigned_count,
        'missing_coords_count': missing_coords_count,
        'multi_template_count': multi_template_count,
        'total_count': len(cust_items)
    })


@app.route('/api/master_customers/<int:cust_id>', methods=['DELETE'])
@permission_required('customers.archive')
def delete_master_customer(cust_id):
    cust = db.session.get(MasterCustomer, cust_id)
    if not cust:
        return jsonify({'success': False, 'error': 'Customer not found'}), 404

    cust.customer_status = 'ARCHIVED'
    db.session.commit()
    return jsonify({'success': True, 'message': 'Customer archived successfully.'})


UNRESOLVABLE_LOCATION_MSG = (
    "Unable to determine this customer's location. "
    "Please update the address or coordinates before adding the customer to the template."
)


def _is_valid_coord_pair(lat, lng):
    import math
    if lat is None or lng is None:
        return False, None, None
    try:
        f_lat = float(lat)
        f_lng = float(lng)
    except (ValueError, TypeError):
        return False, None, None
    if not (math.isfinite(f_lat) and math.isfinite(f_lng)):
        return False, None, None
    if abs(f_lat) < 1e-6 and abs(f_lng) < 1e-6:
        return False, None, None
    if not (-90.0 <= f_lat <= 90.0 and -180.0 <= f_lng <= 180.0):
        return False, None, None
    return True, f_lat, f_lng


def _parse_coord_str(val):
    if not val or not isinstance(val, str):
        return None
    parts = [p.strip() for p in val.split(',')]
    if len(parts) < 2:
        return None
    ok, la, ln = _is_valid_coord_pair(parts[0], parts[1])
    return (la, ln) if ok else None


def _resolve_master_customer_location(master_cust):
    """
    Resolve customer coordinates without modifying MasterCustomer:
      1. Existing valid lat/lng
      2. Google Maps URL coordinate extraction / resolution
      3. Existing geocode_address_robust(address)
    Returns (lat, lng, coord_source, geocode_quality) or (None, None, None, None).
    """
    ok, lat_f, lng_f = _is_valid_coord_pair(master_cust.lat, master_cust.lng)
    if ok:
        return (
            lat_f,
            lng_f,
            master_cust.coord_source or 'MANUAL',
            master_cust.geocode_quality or 'EXACT'
        )

    for url_cand in (master_cust.google_maps_url, master_cust.location_url):
        if url_cand and isinstance(url_cand, str) and url_cand.strip():
            f_lat, f_lng = _extract_or_resolve_gmaps_coords(url_cand)
            ok_u, f_lat, f_lng = _is_valid_coord_pair(f_lat, f_lng)
            if ok_u:
                return f_lat, f_lng, 'MAPS_URL', 'EXACT'

    addr = (master_cust.address or '').strip()
    if addr and not addr.lower().startswith(('http://', 'https://')):
        # Extract literal coords if user typed them in address
        a_lat, a_lng = extract_lat_lng(addr)
        ok_a, a_lat, a_lng = _is_valid_coord_pair(a_lat, a_lng)
        if ok_a:
            return a_lat, a_lng, 'MANUAL', 'EXACT'

        glat, glng, gqual = geocode_address_robust(addr)
        ok_g, glat, glng = _is_valid_coord_pair(glat, glng)
        if ok_g and gqual != 'FAILED':
            return glat, glng, 'GEOCODE', gqual or 'APPROXIMATE'

    return None, None, None, None


def _populate_pairwise_costs_for_coords(coords):
    """
    Populate leg_cache for all pairs among coords using Google Distance Matrix API
    (if GMAPS_API_KEY is configured), OSRM table API, and geodesic fallback.
    """
    from geopy.distance import geodesic
    unique_pts = []
    seen = set()
    for pt in coords:
        ok, la, ln = _is_valid_coord_pair(pt[0], pt[1]) if pt else (False, None, None)
        if not ok:
            continue
        rpt = (round(la, 5), round(ln, 5))
        if rpt not in seen:
            seen.add(rpt)
            unique_pts.append(rpt)

    if len(unique_pts) < 2:
        return

    uncached_pairs = [
        (u, v) for u in unique_pts for v in unique_pts
        if u != v and (u, v) not in leg_cache
    ]
    if not uncached_pairs:
        return

    gmaps_key = os.environ.get('GMAPS_API_KEY')
    filled_via_remote = False

    if gmaps_key and len(unique_pts) <= 25:
        try:
            origins = "|".join(f"{p[0]},{p[1]}" for p in unique_pts)
            destinations = origins
            url = (
                f"https://maps.googleapis.com/maps/api/distancematrix/json"
                f"?origins={origins}&destinations={destinations}&mode=driving&key={gmaps_key}"
            )
            res = requests.get(url, timeout=8)
            if res.status_code == 200:
                data = res.json()
                rows = data.get('rows', [])
                if len(rows) == len(unique_pts):
                    for i, row in enumerate(rows):
                        elements = row.get('elements', [])
                        for j, elem in enumerate(elements):
                            if i != j and j < len(unique_pts) and elem.get('status') == 'OK':
                                dur = elem.get('duration_in_traffic', elem.get('duration', {})).get('value')
                                dist = elem.get('distance', {}).get('value')
                                if dur is not None and dist is not None:
                                    leg_cache[(unique_pts[i], unique_pts[j])] = (float(dur), float(dist))
                    filled_via_remote = True
        except Exception as gm_err:
            print(f"GMAPS matrix error in template insertion: {gm_err}")

    if not filled_via_remote and not gmaps_key and len(unique_pts) <= 50:
        try:
            coords_str = ";".join(f"{p[1]},{p[0]}" for p in unique_pts)
            osrm_url = f"https://router.project-osrm.org/table/v1/driving/{coords_str}?annotations=duration,distance"
            res = requests.get(osrm_url, timeout=4)
            if res.status_code == 200:
                data = res.json()
                durations = data.get('durations') or []
                distances = data.get('distances') or []
                if data.get('code') == 'Ok' and len(durations) == len(unique_pts) and len(distances) == len(unique_pts):
                    for i in range(len(unique_pts)):
                        for j in range(len(unique_pts)):
                            if i != j and durations[i][j] is not None and distances[i][j] is not None:
                                leg_cache[(unique_pts[i], unique_pts[j])] = (float(durations[i][j]), float(distances[i][j]))
        except Exception:
            pass

    for u, v in uncached_pairs:
        if (u, v) not in leg_cache:
            dist_m = float(geodesic(u, v).meters)
            time_s = dist_m / 10.0
            leg_cache[(u, v)] = (time_s, dist_m)


def _pair_travel_cost(pt_a, pt_b):
    from geopy.distance import geodesic
    oka, la1, ln1 = _is_valid_coord_pair(pt_a[0], pt_a[1]) if pt_a else (False, None, None)
    okb, la2, ln2 = _is_valid_coord_pair(pt_b[0], pt_b[1]) if pt_b else (False, None, None)
    if not (oka and okb):
        return (0.0, 0.0)
    ra = (round(la1, 5), round(ln1, 5))
    rb = (round(la2, 5), round(ln2, 5))
    if ra == rb:
        return (0.0, 0.0)
    cached = leg_cache.get((ra, rb))
    if cached is not None:
        return (float(cached[0]), float(cached[1]))
    dist_m = float(geodesic(ra, rb).meters)
    time_s = dist_m / 10.0
    leg_cache[(ra, rb)] = (time_s, dist_m)
    return (time_s, dist_m)


def _extract_template_anchors(meta_dict, group_idx=0):
    start_pt = None
    end_pt = None
    try:
        sc_raw = meta_dict.get('start_coords')
        if sc_raw:
            sc_list = json.loads(sc_raw) if isinstance(sc_raw, str) else sc_raw
            if isinstance(sc_list, list) and sc_list:
                start_pt = _parse_coord_str(str(sc_list[min(group_idx, len(sc_list) - 1)]))
        elif meta_dict.get('start_coord'):
            start_pt = _parse_coord_str(str(meta_dict.get('start_coord')))
    except Exception:
        start_pt = None

    try:
        ec_raw = meta_dict.get('end_coords')
        if ec_raw:
            ec_list = json.loads(ec_raw) if isinstance(ec_raw, str) else ec_raw
            if isinstance(ec_list, list) and ec_list:
                end_pt = _parse_coord_str(str(ec_list[min(group_idx, len(ec_list) - 1)]))
        elif meta_dict.get('end_coord'):
            end_pt = _parse_coord_str(str(meta_dict.get('end_coord')))
    except Exception:
        end_pt = None
    return start_pt, end_pt


def _insert_customer_geographically(cust_list, meta_dict, master_cust, new_lat, new_lng, coord_source, geocode_quality):
    """
    Insert a MasterCustomer into the optimal geographic position in a SavedTemplate's
    existing customer sequence by minimizing added route travel cost across all feasible slots.
    Preserves existing stops' relative order and all template settings.
    """
    m_url = master_cust.google_maps_url or master_cust.location_url or ''
    new_pt = (float(new_lat), float(new_lng))

    # Group stops by existing truck_id preserving insertion/stop_number order
    grouped = {}
    group_order = []
    for idx, c in enumerate(cust_list):
        raw_tid = c.get('truck_id')
        g_key = raw_tid if raw_tid is not None else '__unassigned__'
        if g_key not in grouped:
            grouped[g_key] = []
            group_order.append(g_key)
        grouped[g_key].append((idx, c))

    if not group_order:
        g_key = '__unassigned__'
        group_order = [g_key]
        grouped[g_key] = []

    best_choice = None  # ((delta_time, delta_dist, group_rank, pos), g_key, pos, real_stops, depot_stops)
    points_to_cache = [new_pt]

    prepared_groups = {}
    for g_rank, g_key in enumerate(group_order):
        entries = grouped[g_key]
        real_items = []
        depot_items = []
        for orig_idx, item in entries:
            item_id = int(item.get('id') or 0) if str(item.get('id') or '0').lstrip('-').isdigit() else 0
            if item_id <= -1000 or item.get('name') == 'End Location / Depot':
                depot_items.append(item)
            else:
                seq_val = item.get('stop_number')
                sort_seq = int(seq_val) if seq_val is not None else (orig_idx + 1)
                real_items.append((sort_seq, orig_idx, item))
        real_items.sort(key=lambda x: (x[0], x[1]))
        real_stops = [x[2] for x in real_items]

        start_pt, end_pt = _extract_template_anchors(meta_dict or {}, g_rank)
        if depot_items:
            ok_d, d_la, d_ln = _is_valid_coord_pair(depot_items[-1].get('lat'), depot_items[-1].get('lng'))
            if ok_d:
                end_pt = (d_la, d_ln)

        if start_pt:
            points_to_cache.append(start_pt)
        if end_pt:
            points_to_cache.append(end_pt)
        for s in real_stops:
            ok_s, s_la, s_ln = _is_valid_coord_pair(s.get('lat'), s.get('lng'))
            if ok_s:
                points_to_cache.append((s_la, s_ln))

        prepared_groups[g_key] = (g_rank, real_stops, depot_items, start_pt, end_pt)

    _populate_pairwise_costs_for_coords(points_to_cache)

    def _stop_pt(stop_dict):
        ok_s, s_la, s_ln = _is_valid_coord_pair(stop_dict.get('lat'), stop_dict.get('lng'))
        return (s_la, s_ln) if ok_s else None

    for g_key in group_order:
        g_rank, real_stops, depot_items, start_pt, end_pt = prepared_groups[g_key]
        k = len(real_stops)
        if k == 0:
            cost_tuple = (0.0, 0.0, g_rank, 0)
            if best_choice is None or cost_tuple < best_choice[0]:
                best_choice = (cost_tuple, g_key, 0, real_stops, depot_items)
            continue

        for pos in range(k + 1):
            if pos == 0:
                nxt_pt = _stop_pt(real_stops[0])
                if start_pt and nxt_pt:
                    t1, d1 = _pair_travel_cost(start_pt, new_pt)
                    t2, d2 = _pair_travel_cost(new_pt, nxt_pt)
                    t0, d0 = _pair_travel_cost(start_pt, nxt_pt)
                    dt, dd = (t1 + t2 - t0), (d1 + d2 - d0)
                elif nxt_pt:
                    dt, dd = _pair_travel_cost(new_pt, nxt_pt)
                else:
                    dt, dd = (0.0, 0.0)
            elif pos == k:
                prev_pt = _stop_pt(real_stops[-1])
                if prev_pt and end_pt:
                    t1, d1 = _pair_travel_cost(prev_pt, new_pt)
                    t2, d2 = _pair_travel_cost(new_pt, end_pt)
                    t0, d0 = _pair_travel_cost(prev_pt, end_pt)
                    dt, dd = (t1 + t2 - t0), (d1 + d2 - d0)
                elif prev_pt:
                    dt, dd = _pair_travel_cost(prev_pt, new_pt)
                else:
                    dt, dd = (0.0, 0.0)
            else:
                prev_pt = _stop_pt(real_stops[pos - 1])
                nxt_pt = _stop_pt(real_stops[pos])
                if prev_pt and nxt_pt:
                    t1, d1 = _pair_travel_cost(prev_pt, new_pt)
                    t2, d2 = _pair_travel_cost(new_pt, nxt_pt)
                    t0, d0 = _pair_travel_cost(prev_pt, nxt_pt)
                    dt, dd = (t1 + t2 - t0), (d1 + d2 - d0)
                elif prev_pt:
                    dt, dd = _pair_travel_cost(prev_pt, new_pt)
                elif nxt_pt:
                    dt, dd = _pair_travel_cost(new_pt, nxt_pt)
                else:
                    dt, dd = (0.0, 0.0)

            score = (round(dt, 3), round(dd, 3), g_rank, pos)
            if best_choice is None or score < best_choice[0]:
                best_choice = (score, g_key, pos, real_stops, depot_items)

    best_score, target_g_key, insert_pos, _, _ = best_choice
    target_truck_val = None if target_g_key == '__unassigned__' else target_g_key

    # Allocate a unique template-local stop ID distinct from MasterCustomer.id
    max_local_id = 0
    for existing_stop in cust_list:
        if not isinstance(existing_stop, dict):
            continue
        try:
            eid = int(existing_stop.get('id') or 0)
            if eid > max_local_id:
                max_local_id = eid
        except (ValueError, TypeError):
            pass
    try:
        from flask import has_app_context
        if has_app_context():
            max_db_cust = db.session.query(db.func.max(Customer.id)).scalar() or 0
            max_local_id = max(max_local_id, int(max_db_cust))
    except Exception:
        pass
    local_stop_id = max_local_id + 1

    new_stop = {
        'id': local_stop_id,
        'master_customer_id': master_cust.id,
        'name': master_cust.name,
        'phone': master_cust.phone or '',
        'address': master_cust.address or '',
        'location_url': m_url,
        'google_maps_url': m_url,
        'lat': float(new_lat),
        'lng': float(new_lng),
        'status': 'PENDING',
        'truck_id': target_truck_val,
        'stop_number': insert_pos + 1,
        'confirmation': 'NOT_CONFIRMED',
        'deliver_bag': bool(master_cust.deliver_bag),
        'customer_status': master_cust.customer_status or 'ACTIVE',
        'geocode_quality': geocode_quality or 'UNKNOWN',
        'coord_source': coord_source or 'UNKNOWN',
        'is_manually_corrected': bool(master_cust.is_manually_corrected)
    }

    updated_list = []
    for g_key in group_order:
        _, real_stops, depot_items, _, _ = prepared_groups[g_key]
        if g_key == target_g_key:
            real_stops = list(real_stops)
            real_stops.insert(insert_pos, new_stop)
        for seq_idx, item in enumerate(real_stops, start=1):
            item['stop_number'] = seq_idx
            updated_list.append(item)
        for d_offset, d_item in enumerate(depot_items, start=len(real_stops) + 1):
            d_item['stop_number'] = d_offset
            updated_list.append(d_item)

    return updated_list, new_stop, insert_pos, insert_pos + 1, {
        'added_time_s': best_score[0],
        'added_distance_m': best_score[1]
    }


@app.route('/api/templates/<int:template_id>', methods=['GET'])
@permission_required('templates.view')
def get_template_detail(template_id):
    template = db.session.get(SavedTemplate, template_id)
    if not template or getattr(template, 'is_assigned_instance', False):
        return jsonify({'success': False, 'error': 'Template not found'}), 404
    import json
    try:
        cust_list = json.loads(template.customers_json or '[]')
    except Exception:
        cust_list = []
    try:
        meta_dict = json.loads(template.metadata_json or '{}')
    except Exception:
        meta_dict = {}
    cust_list_sorted = sorted(
        cust_list,
        key=lambda c: (int(c.get('truck_id') or 0), int(c.get('stop_number') or 999999))
    )
    return jsonify({
        'success': True,
        'template': {
            'id': template.id,
            'name': template.name,
            'created_at': template.created_at.strftime('%Y-%m-%d %H:%M:%S') if template.created_at else '',
            'metadata': meta_dict,
            'customers': cust_list_sorted
        }
    })


@app.route('/api/templates/<int:template_id>/add_customer', methods=['POST'])
@permission_required('templates.add_customer')
def add_customer_to_template(template_id):
    data = request.get_json(silent=True) or {}
    customer_id = data.get('customer_id')
    customer_ids = data.get('customer_ids')

    if not customer_id and not customer_ids:
        return jsonify({'success': False, 'error': 'customer_id or customer_ids is required'}), 400

    import json
    with assignment_coordination_guard():
        template = db.session.get(SavedTemplate, template_id)
        if not template or getattr(template, 'is_assigned_instance', False):
            return jsonify({'success': False, 'error': 'Template not found or is an assigned active route'}), 404

        cust_list = json.loads(template.customers_json or '[]')
        meta_dict = json.loads(template.metadata_json or '{}')

        def _is_duplicate_in_template(target_mc):
            for c in cust_list:
                if not isinstance(c, dict):
                    continue
                mcid = c.get('master_customer_id')
                if mcid is not None:
                    try:
                        if int(mcid) == int(target_mc.id):
                            return True
                    except (ValueError, TypeError):
                        pass
                c_name = (c.get('name') or '').strip().lower()
                c_addr = (c.get('address') or '').strip().lower()
                m_name = (target_mc.name or '').strip().lower()
                m_addr = (target_mc.address or '').strip().lower()
                if c_name == m_name and c_addr == m_addr and c_name and c_addr:
                    return True
            return False

        if customer_id:
            try:
                cid_int = int(customer_id)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'error': 'Invalid customer_id'}), 400
            master_cust = db.session.get(MasterCustomer, cid_int)
            if not master_cust or getattr(master_cust, 'customer_status', 'ACTIVE') == 'ARCHIVED':
                return jsonify({'success': False, 'error': 'Customer not found'}), 404

            if _is_duplicate_in_template(master_cust):
                return jsonify({'success': False, 'message': 'Already added to this template.', 'error': 'Already added to this template.'}), 409

            res_lat, res_lng, res_src, res_qual = _resolve_master_customer_location(master_cust)
            if res_lat is None or res_lng is None:
                return jsonify({
                    'success': False,
                    'message': UNRESOLVABLE_LOCATION_MSG,
                    'error': UNRESOLVABLE_LOCATION_MSG
                }), 422

            cust_list, new_stop, insert_pos, stop_num, cost_info = _insert_customer_geographically(
                cust_list, meta_dict, master_cust, res_lat, res_lng, res_src, res_qual
            )
            template.customers_json = json.dumps(cust_list)
            db.session.commit()

            return jsonify({
                'success': True,
                'message': f"Customer '{master_cust.name}' added to template '{template.name}' at Stop #{stop_num}.",
                'inserted_index': insert_pos,
                'stop_number': stop_num,
                'truck_id': new_stop.get('truck_id'),
                'additional_cost': cost_info,
                'customer': new_stop,
                'customers': cust_list
            })

        added_count = 0
        skipped_count = 0
        unresolvable = []
        for cid in (customer_ids or []):
            try:
                cid_int = int(cid)
            except (ValueError, TypeError):
                continue
            master_cust = db.session.get(MasterCustomer, cid_int)
            if not master_cust or getattr(master_cust, 'customer_status', 'ACTIVE') == 'ARCHIVED':
                continue
            if _is_duplicate_in_template(master_cust):
                skipped_count += 1
                continue

            res_lat, res_lng, res_src, res_qual = _resolve_master_customer_location(master_cust)
            if res_lat is None or res_lng is None:
                unresolvable.append(master_cust.name)
                continue

            cust_list, _, _, _, _ = _insert_customer_geographically(
                cust_list, meta_dict, master_cust, res_lat, res_lng, res_src, res_qual
            )
            added_count += 1

        if added_count == 0 and unresolvable and skipped_count == 0:
            return jsonify({
                'success': False,
                'message': UNRESOLVABLE_LOCATION_MSG,
                'error': UNRESOLVABLE_LOCATION_MSG
            }), 422

        template.customers_json = json.dumps(cust_list)
        db.session.commit()
        return jsonify({
            'success': True,
            'added': added_count,
            'skipped': skipped_count,
            'unresolvable': unresolvable,
            'customers': cust_list,
            'message': f"Added {added_count} customer(s) to '{template.name}'."
        })

# ============================================================================
# TEMPLATE CUSTOMERS TO MASTER CUSTOMER MIGRATION & SYNCHRONIZATION
# ============================================================================

def migrate_saved_template_customers_to_master(db_session=None):
    """
    One-time & idempotent migration that extracts all customer records from every
    SavedTemplate into the MasterCustomer list (master_customers table).

    Deduplication rules:
    - Direct ID / master_customer_id matching against existing MasterCustomer records.
    - Normalized phone number matching (>= 7 digits).
    - Normalized Google Maps URL and/or extracted GPS coordinates matching.
    - Normalized name AND normalized address matching.
    - Exact coordinates matching with matching name.
    - Two different customers are NEVER merged solely because their names match.
    - Safe ID allocation avoiding collisions with existing MasterCustomer and Customer tables.
    - Enriches each template customer entry in customers_json with master_customer_id.
    - Completely idempotent: safe to run multiple times without creating duplicates.
    - Legacy records missing phone/address/URL are handled safely with fallbacks and flagged for review.
    """
    from flask import has_app_context
    if not has_app_context():
        with app.app_context():
            return migrate_saved_template_customers_to_master(db_session=db.session)

    session = db_session or db.session
    import json
    import re

    templates = session.query(SavedTemplate).filter(
        (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance.is_(None))
    ).order_by(SavedTemplate.id.asc()).all()
    excluded_snapshots_count = session.query(SavedTemplate).filter(
        SavedTemplate.is_assigned_instance == True
    ).count()
    existing_mcs = session.query(MasterCustomer).all()
    initial_master_ids = set(mc.id for mc in existing_mcs)
    seen_existing_mc_ids = set()

    max_master = session.query(db.func.max(MasterCustomer.id)).scalar() or 0
    max_cust = session.query(db.func.max(Customer.id)).scalar() or 0
    next_available_id = max(max_master, max_cust, 0) + 1

    def _norm_mc_name(raw_name):
        s = re.sub(r'\s+', ' ', (raw_name or '').strip().lower())
        return s.strip(' ,;:-')

    id_to_mc = {mc.id: mc for mc in existing_mcs}
    phone_to_mcs = {}
    url_only_to_mcs = {}
    coords_only_to_mcs = {}
    url_name_to_mc = {}
    name_addr_to_mc = {}
    coords_name_to_mc = {}

    def _index_mc(mc):
        n_norm = _norm_mc_name(mc.name)
        if mc.phone:
            p = normalize_phone_for_dedup(mc.phone)
            if p:
                phone_to_mcs.setdefault(p, []).append(mc)
        u = (mc.google_maps_url or mc.location_url or '').strip().lower().rstrip('/')
        if u:
            url_only_to_mcs.setdefault(u, []).append(mc)
            if n_norm:
                url_name_to_mc[(u, n_norm)] = mc
            lat_c, lng_c = extract_coords_from_gmaps_url_fast(u)
            if lat_c is not None and lng_c is not None:
                ck = (round(lat_c, 4), round(lng_c, 4))
                coords_only_to_mcs.setdefault(ck, []).append(mc)
                if n_norm:
                    coords_name_to_mc[(ck[0], ck[1], n_norm)] = mc
        if mc.lat is not None and mc.lng is not None:
            try:
                ck = (round(float(mc.lat), 4), round(float(mc.lng), 4))
                coords_only_to_mcs.setdefault(ck, []).append(mc)
                if n_norm:
                    coords_name_to_mc[(ck[0], ck[1], n_norm)] = mc
            except Exception:
                pass
        a_norm = normalize_address_for_dedup(mc.address)
        if n_norm and a_norm:
            name_addr_to_mc[(n_norm, a_norm)] = mc

    for mc in existing_mcs:
        _index_mc(mc)

    processed_count = 0
    excluded_stops_count = 0
    newly_added_ids = set()
    already_existing_count = 0
    duplicates_skipped_count = 0
    manual_review_items = []
    seen_review_keys = set()

    # Pre-count explicit master_customer_id references across source templates so 1-to-1
    # explicit links remain intact while shared/collided IDs are validated by stop identity.
    mid_ref_counts = {}
    for tmpl in templates:
        try:
            _clist = json.loads(tmpl.customers_json or '[]')
        except Exception:
            continue
        if not isinstance(_clist, list):
            continue
        for _c in _clist:
            if not isinstance(_c, dict):
                continue
            _rid = _c.get('id')
            _cname = (_c.get('name') or '').strip()
            _is_dep = (_cname in ['End Location / Depot', 'Start Location / Depot', 'Depot'] or _c.get('is_depot') is True)
            if not _is_dep and _rid is not None:
                try:
                    if int(_rid) <= -1000:
                        _is_dep = True
                except Exception:
                    pass
            if _is_dep:
                continue
            _rmid = _c.get('master_customer_id')
            if _rmid is not None and str(_rmid).strip() != '':
                try:
                    _rmid_int = int(_rmid)
                    mid_ref_counts[_rmid_int] = mid_ref_counts.get(_rmid_int, 0) + 1
                except Exception:
                    pass

    for tmpl in templates:
        raw_json = tmpl.customers_json
        if not raw_json:
            continue
        try:
            cust_list = json.loads(raw_json)
        except Exception:
            continue
        if not isinstance(cust_list, list):
            continue

        tmpl_modified = False

        for c in cust_list:
            if not isinstance(c, dict):
                excluded_stops_count += 1
                continue

            raw_id = c.get('id')
            c_name = (c.get('name') or '').strip()

            # Skip depot / facility stops
            is_depot = False
            try:
                if raw_id is not None and int(raw_id) <= -1000:
                    is_depot = True
            except Exception:
                pass
            if c_name in ['End Location / Depot', 'Start Location / Depot', 'Depot'] or c.get('is_depot') is True:
                is_depot = True
            if is_depot:
                excluded_stops_count += 1
                continue

            processed_count += 1
            matched_mc = None
            n_norm = _norm_mc_name(c_name)

            # 1. Valid existing master_customer_id check (verify stop identity when shared across multiple stops)
            raw_mid = c.get('master_customer_id')
            a_norm = normalize_address_for_dedup(c.get('address') or '')
            if raw_mid is not None and str(raw_mid).strip() != '':
                try:
                    raw_mid_int = int(raw_mid)
                    if raw_mid_int in id_to_mc:
                        cand_mc = id_to_mc[raw_mid_int]
                        if mid_ref_counts.get(raw_mid_int, 0) <= 1:
                            matched_mc = cand_mc
                        else:
                            mc_n = _norm_mc_name(cand_mc.name)
                            mc_a = normalize_address_for_dedup(cand_mc.address or '')
                            name_matches = bool(n_norm and mc_n and n_norm == mc_n)
                            addr_matches = (
                                bool(a_norm and mc_a and a_norm == mc_a)
                                or (not a_norm and (mc_a == 'address pending verification' or mc_a.startswith('coordinates:')))
                            )
                            if name_matches and addr_matches:
                                matched_mc = cand_mc
                except Exception:
                    pass

            # 2. Same normalized customer name + same normalized address
            if not matched_mc:
                if n_norm and a_norm:
                    na_key = (n_norm, a_norm)
                    if na_key in name_addr_to_mc:
                        matched_mc = name_addr_to_mc[na_key]

            # 3. Same normalized customer name + matching GPS coordinates
            if not matched_mc:
                lat = c.get('lat')
                lng = c.get('lng')
                if lat is not None and lng is not None and n_norm:
                    try:
                        cn_key = (round(float(lat), 4), round(float(lng), 4), n_norm)
                        if cn_key in coords_name_to_mc:
                            matched_mc = coords_name_to_mc[cn_key]
                    except Exception:
                        pass

            # 4. Same normalized customer name + same Google Maps URL (or extracted URL coords)
            if not matched_mc:
                url = (c.get('google_maps_url') or c.get('location_url') or '').strip()
                if url and n_norm:
                    u_clean = url.lower().rstrip('/')
                    if (u_clean, n_norm) in url_name_to_mc:
                        matched_mc = url_name_to_mc[(u_clean, n_norm)]
                    else:
                        ulat, ulng = extract_coords_from_gmaps_url_fast(url)
                        if ulat is not None and ulng is not None:
                            ukey = (round(ulat, 4), round(ulng, 4), n_norm)
                            if ukey in coords_name_to_mc:
                                matched_mc = coords_name_to_mc[ukey]

            if matched_mc:
                if matched_mc.id in initial_master_ids and matched_mc.id not in seen_existing_mc_ids:
                    already_existing_count += 1
                    seen_existing_mc_ids.add(matched_mc.id)
                else:
                    duplicates_skipped_count += 1

                if c.get('master_customer_id') != matched_mc.id:
                    c['master_customer_id'] = matched_mc.id
                    tmpl_modified = True
            else:
                # Create NEW MasterCustomer
                review_reasons = []

                name_val = c_name or f"Customer {raw_id or next_available_id}"
                if not c_name:
                    review_reasons.append("Missing customer name; defaulted to generic name")

                raw_addr = (c.get('address') or '').strip()
                lat_val = c.get('lat')
                lng_val = c.get('lng')
                if raw_addr:
                    addr_val = raw_addr
                else:
                    if lat_val is not None and lng_val is not None:
                        try:
                            addr_val = f"Coordinates: {float(lat_val):.6f}, {float(lng_val):.6f}"
                            review_reasons.append("Missing address; auto-generated fallback from GPS coordinates")
                        except Exception:
                            addr_val = "Address Pending Verification"
                            review_reasons.append("Missing address; invalid coordinates")
                    else:
                        addr_val = "Address Pending Verification"
                        review_reasons.append("Missing address; requires manual verification")

                raw_phone = (c.get('phone') or '').strip()
                if raw_phone:
                    is_ph_ok, ph_msg = validate_phone_number(raw_phone)
                    if is_ph_ok:
                        phone_val = ph_msg
                    else:
                        phone_val = raw_phone
                        review_reasons.append(f"Phone number requires review ({raw_phone}): {ph_msg}")
                else:
                    phone_val = None
                    review_reasons.append("Missing phone number")

                raw_url = (c.get('google_maps_url') or c.get('location_url') or '').strip()
                is_coords_ok, lat_f, lng_f, _ = validate_coordinates(lat_val, lng_val)
                if (not is_coords_ok or lat_f is None or lng_f is None) and raw_url:
                    clat, clng = extract_coords_from_gmaps_url_fast(raw_url)
                    if clat is not None and clng is not None:
                        lat_f, lng_f = clat, clng

                if raw_url:
                    is_u_ok, u_msg = validate_google_maps_url(raw_url)
                    if not is_u_ok:
                        review_reasons.append(f"Google Maps URL does not meet standards: {raw_url}")
                    url_val = raw_url
                else:
                    if lat_f is not None and lng_f is not None:
                        url_val = f"https://www.google.com/maps?q={lat_f:.6f},{lng_f:.6f}"
                    else:
                        url_val = ""
                        review_reasons.append("Missing Google Maps URL")

                if lat_f is None or lng_f is None:
                    review_reasons.append("Missing latitude/longitude coordinates")

                # Ambiguous identity signals (NEVER auto-merge on phone-only or location-only!)
                conflict_mc = None
                if phone_val:
                    p_norm_new = normalize_phone_for_dedup(phone_val)
                    if p_norm_new and p_norm_new in phone_to_mcs:
                        for cand_mc in phone_to_mcs[p_norm_new]:
                            if _norm_mc_name(cand_mc.name) != n_norm:
                                conflict_mc = conflict_mc or cand_mc
                                review_reasons.append(f"Shared phone number with existing Master Customer '{cand_mc.name}' (ID #{cand_mc.id}); not automatically merged")
                                break
                if url_val:
                    u_clean_new = url_val.lower().rstrip('/')
                    if u_clean_new in url_only_to_mcs:
                        for cand_mc in url_only_to_mcs[u_clean_new]:
                            if _norm_mc_name(cand_mc.name) != n_norm:
                                conflict_mc = conflict_mc or cand_mc
                                review_reasons.append(f"Shared Google Maps URL with existing Master Customer '{cand_mc.name}' (ID #{cand_mc.id}); not automatically merged")
                                break
                if lat_f is not None and lng_f is not None:
                    ck_new = (round(lat_f, 4), round(lng_f, 4))
                    if ck_new in coords_only_to_mcs:
                        for cand_mc in coords_only_to_mcs[ck_new]:
                            if _norm_mc_name(cand_mc.name) != n_norm:
                                conflict_mc = conflict_mc or cand_mc
                                review_reasons.append(f"Shared GPS coordinates with existing Master Customer '{cand_mc.name}' (ID #{cand_mc.id}); not automatically merged")
                                break

                # ID allocation
                candidate_id = None
                if c.get('master_customer_id'):
                    try:
                        cand_id_int = int(c.get('master_customer_id'))
                        if cand_id_int > 0 and cand_id_int not in id_to_mc:
                            candidate_id = cand_id_int
                    except Exception:
                        pass
                if not candidate_id:
                    candidate_id = next_available_id
                    next_available_id += 1
                else:
                    next_available_id = max(next_available_id, candidate_id + 1)

                deliver_bag = bool(c.get('deliver_bag', False))
                c_status = c.get('customer_status') or 'ACTIVE'
                geo_qual = c.get('geocode_quality') or ('EXACT' if (lat_f is not None and lng_f is not None) else 'UNKNOWN')
                coord_src = c.get('coord_source') or ('TEMPLATE' if (lat_f is not None and lng_f is not None) else 'UNKNOWN')
                man_corr = bool(c.get('is_manually_corrected', False))

                new_mc = MasterCustomer(
                    id=candidate_id,
                    name=name_val,
                    phone=phone_val,
                    address=addr_val,
                    location_url=url_val,
                    google_maps_url=url_val,
                    lat=lat_f,
                    lng=lng_f,
                    deliver_bag=deliver_bag,
                    customer_status=c_status,
                    geocode_quality=geo_qual,
                    coord_source=coord_src,
                    is_manually_corrected=man_corr
                )
                session.add(new_mc)
                id_to_mc[new_mc.id] = new_mc
                _index_mc(new_mc)

                # Partition mutually exclusively: either clean newly_added OR requires_manual_review
                if review_reasons:
                    review_key = (new_mc.id, tmpl.id)
                    if review_key not in seen_review_keys:
                        seen_review_keys.add(review_key)
                        manual_review_items.append({
                            'template_id': tmpl.id,
                            'template_name': tmpl.name,
                            'customer_id': c.get('id'),
                            'master_customer_id': new_mc.id,
                            'existing_master_customer_id': conflict_mc.id if conflict_mc else None,
                            'existing_master_customer_name': conflict_mc.name if conflict_mc else None,
                            'name': name_val,
                            'phone': phone_val,
                            'address': addr_val,
                            'google_maps_url': url_val,
                            'lat': lat_f,
                            'lng': lng_f,
                            'reasons': review_reasons
                        })
                else:
                    newly_added_ids.add(new_mc.id)

                c['master_customer_id'] = new_mc.id
                tmpl_modified = True

        if tmpl_modified:
            tmpl.customers_json = json.dumps(cust_list)

    session.commit()

    return {
        'success': True,
        'templates_scanned': len(templates),
        'processed': processed_count,
        'newly_added': len(newly_added_ids),
        'already_existing': already_existing_count,
        'duplicates_skipped': duplicates_skipped_count,
        'requires_manual_review': len(manual_review_items),
        'total_created': len(newly_added_ids) + len(manual_review_items),
        'excluded_stops': excluded_stops_count,
        'excluded_snapshots': excluded_snapshots_count,
        'manual_review_items': manual_review_items
    }


@app.route('/api/admin/migrate_template_customers', methods=['POST'])
@any_permission_required('customers.create', 'customers.import_excel', 'customers.import_word', 'customers.import_csv')
def api_migrate_template_customers():
    try:
        stats = migrate_saved_template_customers_to_master()
        return jsonify(stats)
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': f"Migration failed: {str(e)}"}), 500


@app.route('/api/admin/migrate_template_customers/status', methods=['GET'])
@permission_required('customers.view')
def api_migrate_template_customers_status():
    master_count = MasterCustomer.query.count()
    tmpl_count = SavedTemplate.query.filter(
        (SavedTemplate.is_assigned_instance == False) | (SavedTemplate.is_assigned_instance.is_(None))
    ).count()
    snap_count = SavedTemplate.query.filter(
        SavedTemplate.is_assigned_instance == True
    ).count()
    return jsonify({
        'success': True,
        'master_customers_count': master_count,
        'saved_templates_count': tmpl_count,
        'assigned_snapshots_excluded': snap_count
    })

# ============================================================================
# BULK MASTER CUSTOMER IMPORT (EXCEL, WORD, CSV)
# ============================================================================

import_preview_cache = {}

def normalize_header(header_str):
    if not header_str:
        return ''
    h = str(header_str).strip().lower()
    h = re.sub(r'[\*\(\)]', '', h)
    h = re.sub(r'\b(optional|required|mandatory)\b', '', h)
    return re.sub(r'[\s_\-]+', ' ', h).strip()

def map_column_headers(headers):
    field_synonyms = {
        'name': ['customer name', 'name', 'client name', 'customer', 'client', 'full name', 'party name'],
        'address': ['customer address', 'address', 'location', 'addr', 'street', 'street address', 'site address'],
        'phone': ['phone number', 'phone', 'mobile number', 'mobile', 'contact number', 'contact', 'cell', 'telephone', 'tel', 'phone no', 'mobile no'],
        'location_url': [
            'google maps location url', 'google maps url', 'maps location url', 'location url',
            'google maps link', 'google map link', 'maps link', 'map link', 'google maps',
            'google map', 'maps url', 'map url', 'location link', 'url', 'map'
        ],
        'lat': ['latitude', 'lat'],
        'lng': ['longitude', 'lng', 'long'],
        'deliver_bag': ['deliver bag', 'bag', 'delivery bag', 'deliver bag?', 'bag deliver', 'bag delivery']
    }
    
    mapping = {}
    used_indices = set()
    
    for field, synonyms in field_synonyms.items():
        for idx, h in enumerate(headers):
            if idx in used_indices:
                continue
            norm = normalize_header(h)
            if norm in synonyms:
                mapping[field] = idx
                used_indices.add(idx)
                break

    if 'name' not in mapping:
        for idx, h in enumerate(headers):
            if idx in used_indices:
                continue
            norm = normalize_header(h)
            if 'name' in norm:
                mapping['name'] = idx
                used_indices.add(idx)
                break

    if 'address' not in mapping:
        for idx, h in enumerate(headers):
            if idx in used_indices:
                continue
            norm = normalize_header(h)
            if 'address' in norm or 'street' in norm:
                mapping['address'] = idx
                used_indices.add(idx)
                break

    if 'phone' not in mapping:
        for idx, h in enumerate(headers):
            if idx in used_indices:
                continue
            norm = normalize_header(h)
            if 'phone' in norm or 'mobile' in norm or 'contact' in norm:
                mapping['phone'] = idx
                used_indices.add(idx)
                break

    if 'location_url' not in mapping:
        for idx, h in enumerate(headers):
            if idx in used_indices:
                continue
            norm = normalize_header(h)
            if 'map' in norm or 'url' in norm or 'link' in norm:
                mapping['location_url'] = idx
                used_indices.add(idx)
                break

    return mapping

def _check_mandatory_columns(col_mapping, raw_headers):
    mandatory_fields = ['name', 'address', 'phone', 'location_url']
    missing_cols = [f for f in mandatory_fields if f not in col_mapping]
    if missing_cols:
        col_display = {
            'name': 'Customer Name',
            'address': 'Address',
            'phone': 'Phone Number',
            'location_url': 'Google Maps Location URL'
        }
        missing_names = [col_display[c] for c in missing_cols]
        raise ValueError(f"Uploaded file is missing mandatory column(s): {', '.join(missing_names)}. Detected headers: {raw_headers}. Mandatory columns required: Customer Name, Address, Phone Number, Google Maps Location URL.")

def parse_uploaded_file(file_bytes, filename):
    ext = os.path.splitext(filename)[1].lower()
    if ext == '.doc':
        raise ValueError("Legacy .doc format is not supported. Please save or convert your document as modern .docx format and try again.")
    if ext not in ['.xlsx', '.xls', '.docx', '.csv']:
        raise ValueError(f"Unsupported file format '{ext}'. Supported formats: .xlsx, .xls, .docx, .csv")

    raw_headers = []
    data_rows = []

    if ext == '.xlsx':
        import openpyxl, io
        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
            sheet = wb.worksheets[0]
            rows = list(sheet.iter_rows(values_only=True))
        except Exception as e:
            raise ValueError(f"Failed to read Excel (.xlsx) file: {str(e)}")

        while rows and all(c is None or str(c).strip() == '' for c in rows[0]):
            rows.pop(0)

        if not rows:
            raise ValueError("The uploaded Excel workbook contains no data.")

        raw_headers = [str(c or '').strip() for c in rows[0]]
        col_mapping = map_column_headers(raw_headers)
        _check_mandatory_columns(col_mapping, raw_headers)

        for row_idx, r in enumerate(rows[1:], start=2):
            if all(c is None or str(c).strip() == '' for c in r):
                continue
            row_dict = {'_row_num': row_idx}
            for field, col_idx in col_mapping.items():
                if col_idx < len(r):
                    val = r[col_idx]
                    if isinstance(val, float) and val.is_integer() and field in ['phone']:
                        val = str(int(val))
                    elif val is not None:
                        val = str(val).strip()
                        if val.endswith('.0') and field in ['phone']:
                            val = val[:-2]
                    row_dict[field] = val if val != '' else None
                else:
                    row_dict[field] = None
            data_rows.append(row_dict)

    elif ext == '.xls':
        import xlrd
        try:
            wb = xlrd.open_workbook(file_contents=file_bytes)
            sheet = wb.sheet_by_index(0)
            rows = [sheet.row_values(r) for r in range(sheet.nrows)]
        except Exception as e:
            raise ValueError(f"Failed to read legacy Excel (.xls) file: {str(e)}")

        while rows and all(c is None or str(c).strip() == '' for c in rows[0]):
            rows.pop(0)

        if not rows:
            raise ValueError("The uploaded Excel (.xls) file contains no data.")

        raw_headers = [str(c or '').strip() for c in rows[0]]
        col_mapping = map_column_headers(raw_headers)
        _check_mandatory_columns(col_mapping, raw_headers)

        for row_idx, r in enumerate(rows[1:], start=2):
            if all(c is None or str(c).strip() == '' for c in r):
                continue
            row_dict = {'_row_num': row_idx}
            for field, col_idx in col_mapping.items():
                if col_idx < len(r):
                    val = r[col_idx]
                    if isinstance(val, float) and val.is_integer() and field in ['phone']:
                        val = str(int(val))
                    elif val is not None:
                        val = str(val).strip()
                        if val.endswith('.0') and field in ['phone']:
                            val = val[:-2]
                    row_dict[field] = val if val != '' else None
                else:
                    row_dict[field] = None
            data_rows.append(row_dict)

    elif ext == '.docx':
        import docx, io
        try:
            doc = docx.Document(io.BytesIO(file_bytes))
        except Exception as e:
            raise ValueError(f"Failed to read Word (.docx) file: {str(e)}")

        if not doc.tables:
            raise ValueError("No table found in the Word document. Please format customer records in a table with a header row.")

        target_table = None
        col_mapping = None

        for tbl in doc.tables:
            if len(tbl.rows) >= 2:
                headers = [cell.text.strip() for cell in tbl.rows[0].cells]
                mapping = map_column_headers(headers)
                if 'name' in mapping and 'address' in mapping:
                    target_table = tbl
                    col_mapping = mapping
                    raw_headers = headers
                    break

        if not target_table:
            raise ValueError("No valid customer table found in Word document. Please ensure the table has a header row with Customer Name, Address, Phone Number, and Google Maps Location URL.")

        _check_mandatory_columns(col_mapping, raw_headers)

        for row_idx, row in enumerate(target_table.rows[1:], start=2):
            cells = [c.text.strip() for c in row.cells]
            if all(not c for c in cells):
                continue
            row_dict = {'_row_num': row_idx}
            for field, col_idx in col_mapping.items():
                if col_idx < len(cells):
                    val = cells[col_idx].strip()
                    row_dict[field] = val if val else None
                else:
                    row_dict[field] = None
            data_rows.append(row_dict)

    elif ext == '.csv':
        import csv, io
        text_content = None
        for enc in ['utf-8-sig', 'utf-8', 'latin-1']:
            try:
                text_content = file_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text_content is None:
            raise ValueError("Unable to decode CSV file text encoding.")

        reader = csv.reader(io.StringIO(text_content))
        rows = list(reader)

        while rows and all(c is None or str(c).strip() == '' for c in rows[0]):
            rows.pop(0)

        if not rows:
            raise ValueError("The uploaded CSV contains no data.")

        raw_headers = [str(c or '').strip() for c in rows[0]]
        col_mapping = map_column_headers(raw_headers)
        _check_mandatory_columns(col_mapping, raw_headers)

        for row_idx, r in enumerate(rows[1:], start=2):
            if all(c is None or str(c).strip() == '' for c in r):
                continue
            row_dict = {'_row_num': row_idx}
            for field, col_idx in col_mapping.items():
                if col_idx < len(r):
                    val = r[col_idx].strip()
                    row_dict[field] = val if val != '' else None
                else:
                    row_dict[field] = None
            data_rows.append(row_dict)

    return raw_headers, data_rows


def validate_and_check_duplicates(data_rows):
    existing_customers = MasterCustomer.query.filter(MasterCustomer.customer_status != 'ARCHIVED').all()
    existing_name_addr = {
        (re.sub(r'\s+', ' ', c.name.strip().lower()), normalize_address_for_dedup(c.address)): c.id
        for c in existing_customers
    }

    seen_in_batch = {}

    processed_rows = []
    valid_count = 0
    duplicate_count = 0
    invalid_count = 0

    for r in data_rows:
        row_num = r.get('_row_num', 0)
        raw_name = (r.get('name') or '').strip()
        raw_address = (r.get('address') or '').strip()
        raw_phone = (r.get('phone') or '').strip()
        location_url = (r.get('location_url') or '').strip()
        raw_bag = r.get('deliver_bag')
        deliver_bag = str(raw_bag).strip().lower() in ['true', '1', 'yes', 'y'] if raw_bag is not None else False

        lat_val = r.get('lat')
        lng_val = r.get('lng')

        errors = []
        is_name_ok, clean_name = validate_customer_name(raw_name)
        if not is_name_ok:
            errors.append("Customer name is required")

        is_addr_ok, clean_addr = validate_customer_address(raw_address)
        if not is_addr_ok:
            errors.append("Customer address is required")

        is_phone_ok, phone_err = validate_phone_number(raw_phone)
        if not is_phone_ok:
            errors.append(phone_err)

        is_url_ok, url_err = validate_google_maps_url(location_url)
        if not is_url_ok:
            errors.append(url_err)

        is_coords_ok, lat_f, lng_f, coord_err = validate_coordinates(lat_val, lng_val)
        if not is_coords_ok:
            errors.append(coord_err)
        elif (lat_f is None or lng_f is None) and is_url_ok:
            c_lat, c_lng = extract_coords_from_gmaps_url_fast(location_url)
            if c_lat is not None and c_lng is not None:
                lat_f = c_lat
                lng_f = c_lng

        status = 'VALID'
        message = 'Ready to import'

        if errors:
            status = 'INVALID'
            message = '; '.join(errors)
        else:
            norm_name = re.sub(r'\s+', ' ', clean_name.lower())
            norm_addr = normalize_address_for_dedup(clean_addr)
            key_name_addr = (norm_name, norm_addr)

            if key_name_addr in seen_in_batch:
                status = 'DUPLICATE'
                message = f"Duplicate name & address in file (matches row {seen_in_batch[key_name_addr]})"
            elif key_name_addr in existing_name_addr:
                status = 'DUPLICATE'
                message = f"Already exists in Master List (ID: {existing_name_addr[key_name_addr]})"
            else:
                seen_in_batch[key_name_addr] = row_num

        if status == 'VALID':
            valid_count += 1
        elif status == 'DUPLICATE':
            duplicate_count += 1
        else:
            invalid_count += 1

        processed_rows.append({
            'row_num': row_num,
            'name': raw_name,
            'address': raw_address,
            'phone': raw_phone or '',
            'location_url': location_url or '',
            'google_maps_url': location_url or '',
            'lat': lat_f,
            'lng': lng_f,
            'deliver_bag': deliver_bag,
            'status': status,
            'message': message
        })

    return {
        'total_detected': len(processed_rows),
        'valid_count': valid_count,
        'duplicate_count': duplicate_count,
        'invalid_count': invalid_count,
        'ready_to_import_count': valid_count,
        'rows': processed_rows
    }


@app.route('/api/master_customers/import_preview', methods=['POST'])
@any_permission_required('customers.import_excel', 'customers.import_word', 'customers.import_csv')
def master_customers_import_preview():
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'No file uploaded'}), 400

    file = request.files['file']
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'Empty filename'}), 400

    user = get_current_user()
    if not user:
        return jsonify({'error': 'Unauthorized: Login required'}), 401

    ext = os.path.splitext(file.filename)[1].lower()
    if ext in ['.xlsx', '.xls'] and not user_has_permission(user, 'customers.import_excel'):
        return jsonify({'success': False, 'error': "Forbidden: You do not have permission 'customers.import_excel' to import Excel files"}), 403
    elif ext == '.docx' and not user_has_permission(user, 'customers.import_word'):
        return jsonify({'success': False, 'error': "Forbidden: You do not have permission 'customers.import_word' to import Word files"}), 403
    elif ext == '.csv' and not user_has_permission(user, 'customers.import_csv'):
        return jsonify({'success': False, 'error': "Forbidden: You do not have permission 'customers.import_csv' to import CSV files"}), 403

    file.seek(0, os.SEEK_END)
    size = file.tell()
    file.seek(0)
    if size > 10 * 1024 * 1024:
        return jsonify({'success': False, 'error': 'File size exceeds maximum limit of 10MB.'}), 400

    file_bytes = file.read()
    try:
        raw_headers, data_rows = parse_uploaded_file(file_bytes, file.filename)
    except ValueError as ve:
        return jsonify({'success': False, 'error': str(ve)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'Failed to parse file: {str(e)}'}), 400

    if not data_rows:
        return jsonify({'success': False, 'error': 'No data rows found in the uploaded file.'}), 400

    preview_result = validate_and_check_duplicates(data_rows)
    import uuid
    preview_id = uuid.uuid4().hex
    import_preview_cache[preview_id] = {
        'rows': preview_result['rows'],
        'filename': file.filename,
        'timestamp': time.time()
    }

    now = time.time()
    for k in list(import_preview_cache.keys()):
        if now - import_preview_cache[k]['timestamp'] > 3600:
            import_preview_cache.pop(k, None)

    preview_result['preview_id'] = preview_id
    preview_result['filename'] = file.filename
    preview_result['success'] = True
    return jsonify(preview_result)


@app.route('/api/master_customers/import_confirm', methods=['POST'])
@any_permission_required('customers.import_excel', 'customers.import_word', 'customers.import_csv')
def master_customers_import_confirm():
    data = request.get_json(silent=True) or {}
    preview_id = data.get('preview_id')
    rows_to_import = data.get('rows')

    user = get_current_user()
    if not user:
        return jsonify({'error': 'Unauthorized: Login required'}), 401

    if preview_id and preview_id in import_preview_cache:
        fn = import_preview_cache[preview_id].get('filename', '')
        ext = os.path.splitext(fn)[1].lower()
        if ext in ['.xlsx', '.xls'] and not user_has_permission(user, 'customers.import_excel'):
            return jsonify({'success': False, 'error': "Forbidden: You do not have permission 'customers.import_excel' to import Excel files"}), 403
        elif ext == '.docx' and not user_has_permission(user, 'customers.import_word'):
            return jsonify({'success': False, 'error': "Forbidden: You do not have permission 'customers.import_word' to import Word files"}), 403
        elif ext == '.csv' and not user_has_permission(user, 'customers.import_csv'):
            return jsonify({'success': False, 'error': "Forbidden: You do not have permission 'customers.import_csv' to import CSV files"}), 403

    if not rows_to_import and preview_id:
        cached = import_preview_cache.get(preview_id)
        if cached:
            rows_to_import = cached.get('rows')

    if not rows_to_import:
        return jsonify({'success': False, 'error': 'No customer records provided for import'}), 400

    existing_customers = MasterCustomer.query.filter(MasterCustomer.customer_status != 'ARCHIVED').all()
    existing_name_addr = {
        (re.sub(r'\s+', ' ', c.name.strip().lower()), normalize_address_for_dedup(c.address)): c.id
        for c in existing_customers
    }

    max_master_id = db.session.query(db.func.max(MasterCustomer.id)).scalar() or 0
    max_cust_id = db.session.query(db.func.max(Customer.id)).scalar() or 0
    next_id = max(max_master_id, max_cust_id, 0) + 1

    imported_count = 0
    skipped_duplicates = 0
    skipped_invalid = 0

    try:
        with db.session.begin_nested():
            for r in rows_to_import:
                if r.get('status') == 'INVALID':
                    skipped_invalid += 1
                    continue

                name = (r.get('name') or '').strip()
                address = (r.get('address') or '').strip()
                phone = (r.get('phone') or '').strip()
                location_url = (r.get('location_url') or r.get('google_maps_url') or '').strip()
                deliver_bag = bool(r.get('deliver_bag', False))

                is_name_ok, clean_name = validate_customer_name(name)
                is_addr_ok, clean_addr = validate_customer_address(address)
                is_phone_ok, phone_err = validate_phone_number(phone)
                is_url_ok, url_err = validate_google_maps_url(location_url)
                if not (is_name_ok and is_addr_ok and is_phone_ok and is_url_ok):
                    skipped_invalid += 1
                    continue

                lat = r.get('lat')
                lng = r.get('lng')
                is_coords_ok, lat_f, lng_f, _ = validate_coordinates(lat, lng)
                if not is_coords_ok:
                    skipped_invalid += 1
                    continue
                if (lat_f is None or lng_f is None) and is_url_ok:
                    c_lat, c_lng = extract_coords_from_gmaps_url_fast(location_url)
                    if c_lat is not None and c_lng is not None:
                        lat_f, lng_f = c_lat, c_lng

                norm_name = re.sub(r'\s+', ' ', clean_name.lower())
                norm_address = normalize_address_for_dedup(clean_addr)

                if (norm_name, norm_address) in existing_name_addr:
                    skipped_duplicates += 1
                    continue

                new_cust = MasterCustomer(
                    id=next_id,
                    name=clean_name,
                    address=clean_addr,
                    phone=phone,
                    location_url=location_url,
                    google_maps_url=location_url,
                    lat=lat_f,
                    lng=lng_f,
                    deliver_bag=deliver_bag,
                    customer_status='ACTIVE',
                    geocode_quality='EXACT' if (lat_f is not None and lng_f is not None) else 'UNKNOWN',
                    coord_source='IMPORT' if (lat_f is not None and lng_f is not None) else 'UNKNOWN',
                    is_manually_corrected=(lat_f is not None and lng_f is not None)
                )
                db.session.add(new_cust)
                existing_name_addr[(norm_name, norm_address)] = next_id
                next_id += 1
                imported_count += 1

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': f'Database error during import: {str(e)}'}), 500

    if preview_id:
        import_preview_cache.pop(preview_id, None)

    return jsonify({
        'success': True,
        'imported': imported_count,
        'skipped_duplicates': skipped_duplicates,
        'skipped_invalid': skipped_invalid,
        'message': f'Successfully imported {imported_count} customer(s).'
    })


@app.route('/api/master_customers/import_error_report/<preview_id>', methods=['GET'])
@any_permission_required('customers.import_excel', 'customers.import_word', 'customers.import_csv')
def master_customers_import_error_report(preview_id):
    cached = import_preview_cache.get(preview_id)
    if not cached:
        return jsonify({'success': False, 'error': 'Preview expired or not found. Please upload the file again.'}), 404

    rows = cached.get('rows', [])
    skipped_rows = [r for r in rows if r.get('status') in ['INVALID', 'DUPLICATE']]

    import csv, io
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Row #', 'Customer Name', 'Address', 'Phone Number', 'Google Maps Location URL', 'Latitude', 'Longitude', 'Status', 'Error / Reason'])

    for r in skipped_rows:
        writer.writerow([
            r.get('row_num', ''),
            r.get('name', ''),
            r.get('address', ''),
            r.get('phone', ''),
            r.get('location_url', ''),
            r.get('lat', '') if r.get('lat') is not None else '',
            r.get('lng', '') if r.get('lng') is not None else '',
            r.get('status', ''),
            r.get('message', '')
        ])

    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'import_skipped_report_{preview_id[:8]}.csv'
    )


@app.route('/api/master_customers/sample_excel', methods=['GET'])
@any_permission_required('customers.import_excel', 'customers.view')
def master_customers_sample_excel():
    import openpyxl, io
    from openpyxl.styles import Font, PatternFill, Alignment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customers"

    headers = [
        'Customer Name *',
        'Address *',
        'Phone Number *',
        'Google Maps Location URL *',
        'Latitude (Optional)',
        'Longitude (Optional)'
    ]
    ws.append(headers)

    sample_rows = [
        ['Green Leaf Cafe', '123 Main Street, Ahmedabad', '9876543210', 'https://maps.google.com/?q=23.0225,72.5714', 23.0225, 72.5714]
    ]
    for row in sample_rows:
        ws.append(row)

    header_font = Font(name='Arial', size=11, bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='1D4ED8', end_color='1D4ED8', fill_type='solid')
    for cell in ws[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center', vertical='center')

    for col in ws.columns:
        max_len = max(len(str(cell.value or '')) for cell in col)
        col_letter = col[0].column_letter
        ws.column_dimensions[col_letter].width = max(max_len + 4, 18)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='sample_customers.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/api/master_customers/sample_word', methods=['GET'])
@any_permission_required('customers.import_word', 'customers.view')
def master_customers_sample_word():
    import docx, io

    doc = docx.Document()
    doc.add_heading("TrashTrekyx — Master Customer Import Template", level=1)
    p = doc.add_paragraph(
        "Instructions: Customer Name, Address, Phone Number, and Google Maps Location URL are mandatory. "
        "Latitude and Longitude are optional. Google Maps links must be valid HTTPS URLs (e.g. https://maps.google.com/...). "
        "Rows with missing or invalid mandatory fields will be rejected. Do not alter the header row."
    )
    p.runs[0].font.size = docx.shared.Pt(10)
    p.runs[0].font.italic = True

    headers = [
        'Customer Name *',
        'Address *',
        'Phone Number *',
        'Google Maps Location URL *',
        'Latitude (Optional)',
        'Longitude (Optional)'
    ]
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = 'Table Grid'

    hdr_cells = table.rows[0].cells
    for idx, h in enumerate(headers):
        hdr_cells[idx].text = h
        for p_elem in hdr_cells[idx].paragraphs:
            for run in p_elem.runs:
                run.font.bold = True

    sample_rows = [
        ['Green Leaf Cafe', '123 Main Street, Ahmedabad', '9876543210', 'https://maps.google.com/?q=23.0225,72.5714', '23.0225', '72.5714']
    ]
    for r in sample_rows:
        row_cells = table.add_row().cells
        for idx, val in enumerate(r):
            row_cells[idx].text = str(val)

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='sample_customers.docx',
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    )


@app.route('/api/master_customers/template/excel', methods=['GET'])
@any_permission_required('customers.import_excel', 'customers.view')
def master_customers_template_excel():
    import openpyxl, io
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.comments import Comment

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Customers"

    headers = [
        'Customer Name',
        'Address',
        'Phone Number',
        'Google Maps Location URL',
        'Latitude',
        'Longitude'
    ]
    ws.append(headers)

    font_header = Font(name='Arial', size=11, bold=True, color='FFFFFF')
    fill_mandatory = PatternFill(start_color='1D4ED8', end_color='1D4ED8', fill_type='solid')
    fill_optional = PatternFill(start_color='64748B', end_color='64748B', fill_type='solid')
    align_center = Alignment(horizontal='center', vertical='center', wrap_text=True)

    thin_border = Border(
        left=Side(style='thin', color='CBD5E1'),
        right=Side(style='thin', color='CBD5E1'),
        top=Side(style='thin', color='CBD5E1'),
        bottom=Side(style='thin', color='CBD5E1')
    )

    ws.row_dimensions[1].height = 28

    comments = [
        "MANDATORY: Customer or business full name.",
        "MANDATORY: Customer street address.",
        "MANDATORY: 10-digit mobile phone number.",
        "MANDATORY: Valid Google Maps link (https://maps.google.com/... or https://goo.gl/maps/...).",
        "OPTIONAL: Latitude in decimal format (e.g. 23.0225).",
        "OPTIONAL: Longitude in decimal format (e.g. 72.5714)."
    ]

    for col_idx, cell in enumerate(ws[1], start=1):
        cell.font = font_header
        cell.alignment = align_center
        cell.border = thin_border
        if col_idx <= 4:
            cell.fill = fill_mandatory
        else:
            cell.fill = fill_optional
        if col_idx <= len(comments):
            cell.comment = Comment(comments[col_idx - 1], 'TrashTrekyx')

    font_data = Font(name='Arial', size=10, color='1E293B')
    align_left = Alignment(horizontal='left', vertical='center')
    align_center_data = Alignment(horizontal='center', vertical='center')

    # Add 10 clean blank entry rows ready for user data entry
    for r_idx in range(2, 12):
        ws.row_dimensions[r_idx].height = 22
        for c_idx in range(1, 7):
            cell = ws.cell(row=r_idx, column=c_idx, value='')
            cell.font = font_data
            cell.border = thin_border
            cell.number_format = '@'
            if c_idx in [3, 5, 6]:
                cell.alignment = align_center_data
            else:
                cell.alignment = align_left

    col_widths = {
        'A': 28,
        'B': 38,
        'C': 22,
        'D': 46,
        'E': 16,
        'F': 16
    }
    for col_letter, width in col_widths.items():
        ws.column_dimensions[col_letter].width = width

    ws.freeze_panes = 'A2'

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='TrashTrekyx_Customer_Template.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/api/master_customers/template/word', methods=['GET'])
@any_permission_required('customers.import_word', 'customers.view')
def master_customers_template_word():
    import docx, io
    from docx.shared import Pt, RGBColor
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    doc = docx.Document()

    heading = doc.add_heading("TrashTrekyx — Blank Customer Import Template", level=1)
    if heading.runs:
        heading.runs[0].font.color.rgb = RGBColor(0x1D, 0x4E, 0xD8)

    p_inst = doc.add_paragraph()
    r1 = p_inst.add_run("Instructions: ")
    r1.bold = True
    r1.font.size = Pt(10)

    r2 = p_inst.add_run(
        "Customer Name, Address, Phone Number, and Google Maps Location URL are mandatory fields. "
        "Latitude and Longitude are optional. Google Maps links must be valid HTTPS URLs "
        "(e.g., https://maps.google.com/... or https://goo.gl/maps/...). "
        "Type or paste your customer records directly into the table rows below. "
        "Do not alter or delete the column header row. Blank rows will be ignored automatically during import."
    )
    r2.font.size = Pt(10)
    r2.font.italic = True
    p_inst.paragraph_format.space_after = Pt(14)

    headers = [
        'Customer Name',
        'Address',
        'Phone Number',
        'Google Maps Location URL',
        'Latitude',
        'Longitude'
    ]

    table = doc.add_table(rows=1, cols=len(headers))
    table.style = 'Table Grid'

    hdr_cells = table.rows[0].cells
    for idx, h in enumerate(headers):
        hdr_cells[idx].text = h
        if idx < 4:
            hdr_cells[idx]._tc.get_or_add_tcPr().append(parse_xml('<w:shd ' + nsdecls('w') + ' w:fill="1D4ED8"/>'))
        else:
            hdr_cells[idx]._tc.get_or_add_tcPr().append(parse_xml('<w:shd ' + nsdecls('w') + ' w:fill="64748B"/>'))

        for p_elem in hdr_cells[idx].paragraphs:
            p_elem.alignment = WD_ALIGN_PARAGRAPH.CENTER
            for run in p_elem.runs:
                run.font.bold = True
                run.font.size = Pt(10)
                run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)

    for _ in range(10):
        row_cells = table.add_row().cells
        for c in row_cells:
            c.text = ''

    buf = io.BytesIO()
    doc.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name='TrashTrekyx_Customer_Template.docx',
        mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    )


@app.route('/api/master_customers/template/csv', methods=['GET'])
@any_permission_required('customers.import_csv', 'customers.view')
def master_customers_template_csv():
    import csv, io

    headers = [
        'Customer Name',
        'Address',
        'Phone Number',
        'Google Maps Location URL',
        'Latitude',
        'Longitude'
    ]

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator='\r\n')
    writer.writerow(headers)
    for _ in range(5):
        writer.writerow(['', '', '', '', '', ''])

    csv_bytes = buf.getvalue().encode('utf-8-sig')
    out = io.BytesIO(csv_bytes)
    return send_file(
        out,
        as_attachment=True,
        download_name='TrashTrekyx_Customer_Template.csv',
        mimetype='text/csv'
    )


@app.route('/api/dynamic_recalculate', methods=['POST'])
@permission_required('routes.generate_create')
def dynamic_recalculate():
    import requests
    firebase_url = get_firebase_rtdb_url()
    
    try:
        # Authenticate anonymously as backend
        id_token = get_firebase_token()
        if not id_token:
            return jsonify({'error': 'Backend auth service temporarily unavailable'}), 503
        
        # 1. Fetch current GPS for all trucks
        trucks_res = requests.get(f"{firebase_url}/trucks.json?{get_firebase_auth_param(id_token)}")
        trucks_data = trucks_res.json() or {}
        
        # 2. Fetch all current routes
        routes_res = requests.get(f"{firebase_url}/routes.json?{get_firebase_auth_param(id_token)}")
        routes_data = routes_res.json() or {}
        
        pending_customers = []
        truck_starts = []
        active_truck_ids = []
        
        # For each truck, get its position and pending stops
        trucks_items = trucks_data.items() if isinstance(trucks_data, dict) else enumerate(trucks_data) if isinstance(trucks_data, list) else []
        for truck_id, truck_info in trucks_items:
            if not truck_info: continue
            truck_id = str(truck_id)
            if truck_info.get('status') == 'online' and truck_info.get('currentLat'):
                truck_starts.append((float(truck_info['currentLat']), float(truck_info['currentLng'])))
                active_truck_ids.append(truck_id)
                
                # Get pending stops for this truck
                route_key = f"route_{truck_id}"
                if route_key in routes_data and 'stops' in routes_data[route_key]:
                    stops_raw = routes_data[route_key]['stops']
                    stops_items = stops_raw.items() if isinstance(stops_raw, dict) else enumerate(stops_raw) if isinstance(stops_raw, list) else []
                    for stop_id, stop_info in stops_items:
                        if not stop_info: continue
                        if stop_info.get('status') == 'PENDING':
                            s_lat = float(stop_info['lat']) if stop_info.get('lat') is not None else None
                            s_lng = float(stop_info['lng']) if stop_info.get('lng') is not None else None
                            pending_customers.append({
                                'id': str(stop_id),
                                'name': stop_info.get('name', ''),
                                'address': stop_info.get('address', ''),
                                'phone': stop_info.get('phone', ''),
                                'lat': s_lat,
                                'lng': s_lng,
                                'confirmation': stop_info.get('confirmation', 'NOT_CONFIRMED'),
                                'deliver_bag': bool(stop_info.get('deliver_bag', False)),
                                'customer_status': stop_info.get('customer_status', 'ACTIVE'),
                                'truck_id': truck_id,
                                'status': stop_info.get('status', 'PENDING')
                            })
                            
        unassigned = Customer.query.filter_by(status='PENDING').filter(Customer.truck_id == None).all()
        for c in unassigned:
            pending_customers.append({
                'id': str(c.id),
                'name': c.name,
                'address': c.address,
                'phone': c.phone,
                'lat': c.lat,
                'lng': c.lng,
                'confirmation': c.confirmation or 'NOT_CONFIRMED',
                'deliver_bag': bool(getattr(c, 'deliver_bag', False)),
                'customer_status': getattr(c, 'customer_status', 'ACTIVE') or 'ACTIVE',
                'truck_id': None,
                'status': c.status
            })

        if not truck_starts:
            return jsonify({'error': 'No online trucks found. Open the driver app so it sends GPS data!'}), 400
            
        if not pending_customers:
            return jsonify({'error': 'No pending stops to recalculate.'}), 400
            
        # Filter out end depots from pending_customers and ensure valid coordinates
        real_pending_customers = [c for c in pending_customers if int(c['id']) > -1000 and not (c['confirmation'] == 'CANCELLED' and not c.get('deliver_bag', False)) and c.get('lat') is not None and c.get('lng') is not None]
        
        cancelled_customers = [c for c in pending_customers if c['confirmation'] == 'CANCELLED' and not c.get('deliver_bag', False)]
        cancelled_by_truck = {}
        for c in cancelled_customers:
            tid = str(c['truck_id']) if c['truck_id'] else "1"
            if tid not in cancelled_by_truck: cancelled_by_truck[tid] = []
            cancelled_by_truck[tid].append(c)
        
        # 3. Fetch true end coords from DB
        import json
        end_coords_meta = Metadata.query.filter_by(key='end_coords').first()
        if end_coords_meta:
            saved_ends = json.loads(end_coords_meta.value)
            true_ends = [ (float(x.split(',')[0]), float(x.split(',')[1])) for x in saved_ends ]
            # Map end coords to trucks
            end_coords = [true_ends[min(i, len(true_ends)-1)] for i in range(len(truck_starts))]
        else:
            end_coords = [truck_starts[0]] * len(truck_starts)
        
        aco = ACO_VRP(truck_starts, end_coords, real_pending_customers, num_trucks=len(truck_starts))
        new_routes, _, _ = aco.run()
        
        # Safety check: if solver failed or dropped all pending stops, abort to prevent wiping Firebase!
        total_assigned = sum(len(r) for r in new_routes) if new_routes else 0
        if len(real_pending_customers) > 0 and total_assigned == 0:
            return jsonify({'error': 'Optimizer failed to calculate a feasible route. Live routes preserved.'}), 422
        
        # 4. Write back to Firebase
        updates_by_route = {}
        # First, preserve completed stops for ALL active trucks
        for tid in active_truck_ids:
            route_key = f"route_{tid}"
            updates_by_route[route_key] = {}
            if route_key in routes_data and 'stops' in routes_data[route_key]:
                stops_raw = routes_data[route_key]['stops']
                stops_items = stops_raw.items() if isinstance(stops_raw, dict) else enumerate(stops_raw) if isinstance(stops_raw, list) else []
                for s_id, s_info in stops_items:
                    if s_info and s_info.get('status') != 'PENDING' and int(s_id) > -1000:
                        updates_by_route[route_key][str(s_id)] = s_info

        # Then apply the newly recalculated routes
        for idx, route in enumerate(new_routes):
            if idx < len(active_truck_ids):
                tid = active_truck_ids[idx]
                route_key = f"route_{tid}"
                
                # Determine starting sequence based on existing completed stops
                start_seq = 1 + len(updates_by_route[route_key])
                
                # We overwrite the remaining sequence for this truck
                for seq, cust_id in enumerate(route):
                    # We find the customer data
                    cust = next((c for c in real_pending_customers if c['id'] == str(cust_id) or c['id'] == cust_id), None)
                    if cust:
                        updates_by_route[route_key][str(cust_id)] = {
                            "name": cust['name'],
                            "address": cust['address'],
                            "phone": cust.get('phone', ''),
                            "lat": cust['lat'],
                            "lng": cust['lng'],
                            "sequence": start_seq + seq,
                            "status": "PENDING",
                            "confirmation": cust.get("confirmation", "NOT_CONFIRMED"),
                            "deliver_bag": bool(cust.get("deliver_bag", False)),
                            "customer_status": cust.get("customer_status", "ACTIVE") or "ACTIVE"
                        }
                
                # Append cancelled customers
                if tid in cancelled_by_truck:
                    for c in cancelled_by_truck[tid]:
                        stop_num = len(updates_by_route[route_key])
                        updates_by_route[route_key][str(c['id'])] = {
                            "name": c['name'],
                            "address": c['address'],
                            "phone": c.get('phone', ''),
                            "lat": c['lat'],
                            "lng": c['lng'],
                            "sequence": stop_num + 1,
                            "status": c.get('status', 'PENDING'),
                            "confirmation": "CANCELLED",
                            "deliver_bag": bool(c.get("deliver_bag", False)),
                            "customer_status": getattr(c, "customer_status", "ACTIVE") if not isinstance(c, dict) else c.get("customer_status", "ACTIVE")
                        }
                
                # Re-append End Depot at the end of this truck's route
                depot_lat, depot_lng = end_coords[idx]
                updates_by_route[route_key][str(-1000 - idx)] = {
                    "name": "End Location / Depot",
                    "address": "Return to Depot",
                    "phone": "",
                    "lat": depot_lat,
                    "lng": depot_lng,
                    "sequence": start_seq + len(route),
                    "status": "PENDING",
                    "confirmation": "NOT_CONFIRMED"
                }
                        
        # Now PUT the new assignments individually to clear out old orphaned pending stops on these active routes
        for route_key, stops in updates_by_route.items():
            requests.put(f"{firebase_url}/routes/{route_key}/stops.json?{get_firebase_auth_param(id_token)}", json=stops)
        
        # Update SQL Database so Excel reports stay perfectly synced with live routes
        try:
            for idx, route in enumerate(new_routes):
                if idx < len(active_truck_ids):
                    tid = active_truck_ids[idx]
                    route_key = f"route_{tid}"
                    # Base sequence offsets for SQL
                    completed_count = len([s for s_id, s in updates_by_route[route_key].items() if s.get('status') != 'PENDING' and int(s_id) > -1000])
                    start_seq = completed_count + 1
                    
                    for seq, cust_id in enumerate(route):
                        sql_cust = db.session.get(Customer, int(cust_id))
                        if sql_cust:
                            sql_cust.truck_id = int(tid)
                            sql_cust.stop_number = start_seq + seq
            db.session.commit()
        except Exception as sql_e:
            print("Failed to update SQL assignments:", sql_e)
        
        recompute_route_metrics()
        return jsonify({'success': True, 'recalculated_stops': len(pending_customers)})
        
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    app.run(debug=True, port=5000)
