from flask import Flask, jsonify, request, send_from_directory, send_file, redirect, session
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
import json
import os
import secrets
import io
import ipaddress
import csv
import re
import urllib.parse
from datetime import datetime
import psycopg2
import psycopg2.extras
from werkzeug.exceptions import InternalServerError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# The vintage desk-rolodex frontend, served at /vintage/ against the same API
VINTAGE_DIR = os.path.abspath(os.environ.get(
    'ROLODEX_VINTAGE_DIR', os.path.join(BASE_DIR, 'vintage-rolodex')))

app = Flask(__name__)

# ── Production configuration ───────────────────────────────────────────
# All configurable via environment variables for 12-factor compliance
PORT = int(os.environ.get('ROLODEX_PORT', '5000'))
# Loopback by default; put a reverse proxy in front before exposing it to a network
HOST = os.environ.get('ROLODEX_HOST', '127.0.0.1')
DEBUG = os.environ.get('ROLODEX_DEBUG', '0').lower() in ('1', 'true', 'yes')
# Signs the session cookie. Required on Vercel and in production. Elsewhere, when unset,
# init_db() generates one key and stores it in Postgres, so every worker and every restart
# shares it. Anyone who can read the database can then forge sessions.
# This check must stay above init_db(): a misconfigured production deploy fails before any DB access.
SECRET_KEY = os.environ.get('ROLODEX_SECRET_KEY', '')
# Normalised once: "Production" or "production " must not quietly downgrade a real deployment
IS_PRODUCTION = os.environ.get('ROLODEX_ENV', '').strip().lower() == 'production'
if not SECRET_KEY and (os.environ.get('VERCEL') or IS_PRODUCTION):
    raise RuntimeError('ROLODEX_SECRET_KEY must be set in production')
# Empty = same-origin only (both bundled frontends are served by this app)
CORS_ORIGIN = os.environ.get('ROLODEX_CORS_ORIGIN', '')
# Which peers may set X-Forwarded-For. Empty means trust none: on a direct deployment the
# header is client-controlled, so believing it lets anyone rotate the per-IP login throttle
# by sending a different value each time. Vercel sets it at the edge, so it is trusted
# there. Comma-separated IPs or CIDRs, or "*" to trust every peer (only with a proxy in front).
TRUSTED_PROXIES = os.environ.get('ROLODEX_TRUSTED_PROXIES', '')

def _parse_trusted_proxies(raw):
    """None = trust every peer; otherwise the networks to trust (empty list = trust none)."""
    raw = raw.strip()
    if raw == '*':
        return None
    networks = []
    for part in raw.split(','):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            app.logger.warning('ignoring invalid ROLODEX_TRUSTED_PROXIES entry: not an IP or CIDR')
    return networks

_TRUSTED_PROXY_NETWORKS = _parse_trusted_proxies(TRUSTED_PROXIES)
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Secure by default in production, not only on Vercel: a self-hosted HTTPS deployment that
# forgets ROLODEX_SECURE_COOKIES would otherwise send the session cookie over cleartext.
app.config['SESSION_COOKIE_SECURE'] = bool(
    os.environ.get('VERCEL') or IS_PRODUCTION or os.environ.get('ROLODEX_SECURE_COOKIES'))
app.config['PERMANENT_SESSION_LIFETIME'] = 30 * 24 * 3600

# PostgreSQL configuration
DB_CONFIG = {
    'host': os.environ.get('ROLODEX_DB_HOST', 'localhost'),
    'port': int(os.environ.get('ROLODEX_DB_PORT', '5432')),
    'dbname': os.environ.get('ROLODEX_DB_NAME', 'rolodex'),
    'user': os.environ.get('ROLODEX_DB_USER', 'rolodex'),
    # No built-in default: unset, libpq falls back to PGPASSWORD or ~/.pgpass
    'password': os.environ.get('ROLODEX_DB_PASSWORD'),
}

def _set_cors_headers(response):
    if CORS_ORIGIN:
        response.headers['Access-Control-Allow-Origin'] = CORS_ORIGIN
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
    return response

# ── Security headers ───────────────────────────────────────────────────
# The vintage UI loads one stylesheet, one script and same-origin fonts, and contains no
# inline script or style, so a strict policy needs no 'unsafe-inline'. The favicon is a
# data: URI, hence img-src data:.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'self'; "
    "base-uri 'none'; object-src 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    'Content-Security-Policy': CONTENT_SECURITY_POLICY,
    'X-Content-Type-Options': 'nosniff',
    # frame-ancestors covers modern browsers; X-Frame-Options covers the rest
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'same-origin',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=(), payment=(), usb=()',
    'Cross-Origin-Opener-Policy': 'same-origin',
}
_HSTS = 'max-age=31536000; includeSubDomains'

def _set_security_headers(response):
    for name, value in SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    # Only over TLS: a browser ignores HSTS on plain HTTP, and Vercel terminates TLS for us.
    if request.is_secure or os.environ.get('VERCEL'):
        response.headers.setdefault('Strict-Transport-Security', _HSTS)
    return response

@app.after_request
def add_response_headers(response):
    _set_cors_headers(response)
    return _set_security_headers(response)

@app.before_request
def handle_options():
    if request.method == 'OPTIONS':
        return _set_cors_headers(app.make_response(''))

@app.before_request
def block_cross_site_writes():
    # CSRF defence in depth on top of the SameSite=Lax session cookie, which still lets a
    # sibling subdomain through. Browsers label every request; clients that send neither
    # header (curl, scripts) are not a CSRF vector and pass.
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return None
    origin = request.headers.get('Origin')
    if origin and CORS_ORIGIN and origin == CORS_ORIGIN:
        return None  # the one origin the operator allowed
    cross_site = request.headers.get('Sec-Fetch-Site', 'same-origin') not in ('same-origin', 'none')
    if origin:
        cross_site = cross_site or urllib.parse.urlsplit(origin).netloc != request.host
    if cross_site:
        return jsonify({'error': 'cross-site request blocked'}), 403
    return None

# ── Bad input ──────────────────────────────────────────────────────────

class BadInput(ValueError):
    """Request data we cannot use. The message is shown to people as the 400's `error`."""

@app.errorhandler(BadInput)
def handle_bad_input(e):
    return jsonify({'error': str(e)}), 400

def _storable(value):
    """False when any string in a JSON value has a NUL or a lone surrogate: Postgres can store neither."""
    pending = [value]
    while pending:
        v = pending.pop()
        if isinstance(v, str):
            if '\x00' in v or re.search('[\ud800-\udfff]', v):
                return False
        elif isinstance(v, dict):
            pending += [*v.keys(), *v.values()]
        elif isinstance(v, list):
            pending += v
    return True

@app.before_request
def reject_unstorable_text():
    # One check for every route; get_json() caches, so the view does not parse the body again
    try:
        body = request.get_json(silent=True)
    except RecursionError:
        raise BadInput('the JSON is nested too deeply') from None
    if not _storable([body, request.view_args, list(request.args.values())]):
        raise BadInput('the text contains characters that cannot be stored')

# ── Database helpers ───────────────────────────────────────────────────

# Hosted Postgres integrations on Vercel set POSTGRES_URL (Supabase) or DATABASE_URL (Neon)
DATABASE_URL = os.environ.get('DATABASE_URL') or os.environ.get('POSTGRES_URL', '')

def _dsn_without_supabase_params(url):
    # Supabase's pooled URLs carry a `supa` routing parameter that libpq rejects
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != 'supa']
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))

def get_db_conn():
    if DATABASE_URL:
        return psycopg2.connect(_dsn_without_supabase_params(DATABASE_URL))
    return psycopg2.connect(**DB_CONFIG)

def init_db():
    """Create or upgrade the schema. Returns the stored session key when ROLODEX_SECRET_KEY is unset."""
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            # Every gunicorn worker runs this at import; on a fresh database concurrent
            # CREATE TABLE IF NOT EXISTS calls collide, so serialize them.
            cur.execute("SELECT pg_advisory_xact_lock(727274)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS contacts (
                    id VARCHAR(255) PRIMARY KEY,
                    name VARCHAR(255) NOT NULL,
                    phone VARCHAR(100),
                    email VARCHAR(255),
                    address TEXT,
                    tags JSONB DEFAULT '[]',
                    notes TEXT,
                    avatar TEXT,
                    birthday VARCHAR(50),
                    social JSONB DEFAULT '{}',
                    linked_contacts JSONB DEFAULT '[]',
                    starred BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP NOT NULL
                )
            """)
            # Added for the vintage rolodex frontend; optional for other clients
            cur.execute("ALTER TABLE contacts ADD COLUMN IF NOT EXISTS company VARCHAR(255) DEFAULT ''")
            cur.execute("ALTER TABLE contacts ADD COLUMN IF NOT EXISTS title VARCHAR(255) DEFAULT ''")
            # Accounts. Each contact belongs to one user; contacts saved before accounts existed
            # have no user_id and are not visible to anyone.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    id VARCHAR(255) PRIMARY KEY,
                    email VARCHAR(255) UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    created_at TIMESTAMP NOT NULL
                )
            """)
            cur.execute("ALTER TABLE contacts ADD COLUMN IF NOT EXISTS user_id VARCHAR(255)")
            cur.execute("CREATE INDEX IF NOT EXISTS contacts_user_idx ON contacts (user_id)")
            # Sign-in throttling counters, one row per email or client IP
            cur.execute("""
                CREATE TABLE IF NOT EXISTS login_failures (
                    key VARCHAR(320) PRIMARY KEY,
                    failures INTEGER NOT NULL,
                    window_start TIMESTAMPTZ NOT NULL,
                    locked_until TIMESTAMPTZ
                )
            """)
            # Per-contact reminders and activity log. contact_id has no foreign key on purpose:
            # /save_contacts deletes and re-inserts contacts, and a cascade would wipe these rows.
            # Routes that delete or merge contacts remove or move these rows explicitly.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS reminders (
                    id VARCHAR(255) PRIMARY KEY,
                    contact_id VARCHAR(255) NOT NULL,
                    title VARCHAR(255) NOT NULL,
                    description TEXT DEFAULT '',
                    due_date VARCHAR(50) NOT NULL,
                    completed BOOLEAN DEFAULT FALSE,
                    created_at TIMESTAMP NOT NULL
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS reminders_contact_idx ON reminders (contact_id)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS activities (
                    id VARCHAR(255) PRIMARY KEY,
                    contact_id VARCHAR(255) NOT NULL,
                    type VARCHAR(50) NOT NULL,
                    subject VARCHAR(255) NOT NULL,
                    notes TEXT DEFAULT '',
                    timestamp VARCHAR(50) NOT NULL,
                    created_at TIMESTAMP NOT NULL
                )
            """)
            cur.execute("CREATE INDEX IF NOT EXISTS activities_contact_idx ON activities (contact_id)")
            # One session key for every worker and restart; the advisory lock above makes
            # concurrent first boots agree on a single row
            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key VARCHAR(64) PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            stored_key = None
            if not SECRET_KEY:
                cur.execute(
                    "INSERT INTO app_settings (key, value) VALUES ('secret_key', %s) ON CONFLICT (key) DO NOTHING",
                    (secrets.token_hex(32),))
                cur.execute("SELECT value FROM app_settings WHERE key = 'secret_key'")
                stored_key = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM contacts WHERE user_id IS NULL")
            orphans = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    if orphans:
        app.logger.warning(
            '%d contacts have no owner and are invisible; run: '
            'python3 migrate_to_postgres.py --claim-orphans --owner EMAIL', orphans)
    return stored_key

def _db_unreachable_message(error):
    """One line naming the database we tried (never its password) and how to fix it."""
    if DATABASE_URL:
        parts = urllib.parse.urlsplit(DATABASE_URL)
        host, port, user = parts.hostname, parts.port or 5432, parts.username
    else:
        host, port, user = DB_CONFIG['host'], DB_CONFIG['port'], DB_CONFIG['user']
    first_line = str(error).strip().splitlines()[0] if str(error).strip() else type(error).__name__
    reason = first_line.rsplit('failed: ', 1)[-1]
    message = (f"rolodex: can't reach Postgres at {host}:{port} as user \"{user}\" ({reason}). "
               "Set DATABASE_URL, or ROLODEX_DB_HOST/PORT/NAME/USER/PASSWORD.")
    if not os.environ.get('VERCEL'):
        message += ' Or run ./runner.sh up for a throwaway stack with its own database.'
    return message

# Initialize DB on first import (safe to call multiple times)
try:
    _stored_key = init_db()
except psycopg2.OperationalError as e:
    raise RuntimeError(_db_unreachable_message(e)) from e
app.secret_key = SECRET_KEY or _stored_key

def _new_id():
    return datetime.now().strftime('%Y%m%d%H%M%S%f') + os.urandom(4).hex()

# Contact text columns and their sizes in init_db(); None is unlimited TEXT
CONTACT_TEXT_FIELDS = {
    'name': 255, 'phone': 100, 'email': 255, 'address': None, 'notes': None, 'avatar': None,
    'birthday': 50, 'company': 255, 'title': 255,
}
CONTACT_FIELDS = [*CONTACT_TEXT_FIELDS, 'tags', 'social', 'linked_contacts', 'starred']

def _text(data, key, limit=None):
    """A stripped string field from request JSON; missing or null becomes ''."""
    value = data.get(key)
    if value is None:
        return ''
    if not isinstance(value, str):
        raise BadInput(f'{key} must be text')
    value = value.strip()
    if limit and len(value) > limit:
        raise BadInput(f'{key} must be {limit} characters or fewer')
    return value

def _date_text(data, key):
    """An ISO 8601 date or date-time field, kept as sent; missing or null becomes ''."""
    value = _text(data, key, 50)
    if value:
        try:
            datetime.fromisoformat(value)
        except ValueError:
            raise BadInput(f'{key} must be a date like 2026-01-31') from None
    return value

def _is_text_list(value):
    return isinstance(value, list) and all(isinstance(v, str) for v in value)

def _json_list(data, key, items='strings'):
    """A JSONB list-of-strings field from request JSON; missing or null becomes []."""
    value = data.get(key)
    if value is None:
        return []
    if not _is_text_list(value):
        raise BadInput(f'{key} must be a list of {items}')
    # Keep original case (tags match case-insensitively), drop blanks and duplicates
    return list(dict.fromkeys(v.strip() for v in value if v.strip()))

def _json_object(data, key):
    """A JSONB object field from request JSON; missing or null becomes {}."""
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise BadInput(f'{key} must be an object')
    return value

def _contact_fields(data, fields):
    """The named contact fields from request JSON, checked and ready to store."""
    values = {}
    for field in fields:
        if field == 'tags':
            values[field] = _json_list(data, field)
        elif field == 'linked_contacts':
            values[field] = _json_list(data, field, 'contact IDs')
        elif field == 'social':
            values[field] = _json_object(data, field)
        elif field == 'starred':
            values[field] = bool(data.get(field))
        else:
            values[field] = _text(data, field, CONTACT_TEXT_FIELDS[field])
    return values

def clean_contact(c):
    """A contact from a file or /save_contacts, checked and ready for insert_contact().

    Other apps write numbers for ids and phones and nulls for blanks, so those are converted;
    a value that still doesn't fit its column raises BadInput naming the contact."""
    if not isinstance(c, dict):
        raise BadInput('each contact must be an object')
    if not _storable(c):
        raise BadInput('a contact contains characters that cannot be stored')

    def plain(value):
        return str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value

    data = dict(c)
    for key in ('id', 'createdAt', 'updatedAt', *CONTACT_TEXT_FIELDS):
        data[key] = plain(c.get(key))
    for key in ('tags', 'linked_contacts'):
        if isinstance(data.get(key), list):
            data[key] = [plain(v) for v in data[key] if v is not None]
        data[key] = data.get(key) or None
    try:
        contact = _contact_fields(data, [f for f in CONTACT_FIELDS if f != 'social'])
        contact['social'] = data.get('social') or {}
        if not isinstance(contact['social'], dict):
            raise BadInput('social must be an object')
        contact['id'] = _text(data, 'id', 255) or _new_id()
        contact['createdAt'] = _text(data, 'createdAt')
        contact['updatedAt'] = _text(data, 'updatedAt')
    except BadInput as e:
        raise BadInput(f"contact \"{str(data.get('name') or data.get('id') or 'without a name')[:60]}\": {e}") from None
    return contact

def current_user_id():
    return session.get('uid')

def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_user_id():
            # The frontends show `error` to people; `hint` is for scripts and agents
            return jsonify({
                'error': 'login required',
                'hint': 'sign in with POST /api/v1/auth/login {"email", "password"} and send the '
                        'session cookie back; new account: POST /api/v1/auth/signup',
            }), 401
        return view(*args, **kwargs)
    return wrapper

def _iso(value):
    """Timestamps leave the API as ISO 8601 strings, not Flask's default HTTP-date form."""
    return value.isoformat() if isinstance(value, datetime) else value

def _row_to_dict(row):
    """Convert a RealDictRow to a plain dict with camelCase keys for createdAt/updatedAt."""
    d = dict(row)
    # Rename created_at / updated_at to createdAt / updatedAt for API compat
    d['createdAt'] = _iso(d.pop('created_at', None))
    d['updatedAt'] = _iso(d.pop('updated_at', None))
    # An older import could store the wrong JSON type; one such row must not break the whole list
    for field in ('tags', 'linked_contacts'):
        value = _decoded(d.get(field))
        d[field] = [str(v) for v in value if v is not None] if isinstance(value, list) else []
    social = _decoded(d.get('social'))
    d['social'] = social if isinstance(social, dict) else {}
    return d

def _decoded(value):
    """psycopg2 decodes JSONB itself; a string here is JSON that was encoded twice, or not JSON at all."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value

# The tags column as an array even in a row where an older import stored something else
_TAGS_ARRAY = "CASE WHEN jsonb_typeof(tags) = 'array' THEN tags ELSE '[]'::jsonb END"

def load_contacts(uid):
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT * FROM contacts WHERE user_id = %s ORDER BY created_at", (uid,))
            rows = cur.fetchall()
            return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()

def _contact_row_values(c, uid):
    """The values tuple for one contacts INSERT, with JSON fields encoded and timestamps defaulted."""
    now = datetime.now().isoformat()
    return (
        c.get('id'),
        c.get('name', ''),
        c.get('phone', ''),
        c.get('email', ''),
        c.get('address', ''),
        json.dumps(c.get('tags', [])),
        c.get('notes', ''),
        c.get('avatar', ''),
        c.get('birthday', ''),
        json.dumps(c.get('social', {})),
        json.dumps(c.get('linked_contacts', [])),
        bool(c.get('starred', False)),
        c.get('createdAt') or now,
        c.get('updatedAt') or now,
        c.get('company', ''),
        c.get('title', ''),
        uid,
    )

def insert_contact(cur, c, uid, ignore_conflict=False):
    """Insert one contact for `uid`; the single definition used by the app, /api/v1/import and migrate_to_postgres."""
    conflict = ' ON CONFLICT (id) DO NOTHING' if ignore_conflict else ''
    try:
        cur.execute(
            f"""
            INSERT INTO contacts
            (id, name, phone, email, address, tags, notes, avatar, birthday,
             social, linked_contacts, starred, created_at, updated_at, company, title, user_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s){conflict}
            RETURNING created_at, updated_at
            """,
            _contact_row_values(c, uid),
        )
        # Postgres stores years that Python cannot read back (10000, 44 BC). Reading the dates
        # here refuses them now, instead of failing every later read of this account.
        cur.fetchall()
    except (psycopg2.DataError, ValueError, OverflowError):
        raise BadInput(f"contact \"{c.get('name', '')[:60]}\": createdAt or updatedAt is not a valid date") from None

def _update_contact(cur, contact_id, uid, values):
    """Write checked field values to one of `uid`'s contacts; the updated row, or None when it isn't theirs."""
    params = [json.dumps(v) if isinstance(v, (list, dict)) else v for v in values.values()]
    cur.execute(
        f"UPDATE contacts SET {', '.join(f'{field} = %s' for field in values)}, updated_at = %s "
        "WHERE id = %s AND user_id = %s RETURNING *",
        [*params, datetime.now(), contact_id, uid])
    return cur.fetchone()

def _clean_contact_children(cur, contact_ids):
    """Delete reminders and activity whose contact is gone. Call after removing contacts:
    a contact owned by someone else still exists, so its child rows survive."""
    cur.execute("DELETE FROM reminders r WHERE r.contact_id = ANY(%s) AND NOT EXISTS (SELECT 1 FROM contacts c WHERE c.id = r.contact_id)", (contact_ids,))
    cur.execute("DELETE FROM activities a WHERE a.contact_id = ANY(%s) AND NOT EXISTS (SELECT 1 FROM contacts c WHERE c.id = a.contact_id)", (contact_ids,))

def save_contacts(contacts, uid):
    """Legacy atomic write: replace this user's contacts with the given list (used by /save_contacts)."""
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM contacts WHERE user_id = %s RETURNING id", (uid,))
            old_ids = [r[0] for r in cur.fetchall()]
            for c in contacts:
                insert_contact(cur, c, uid)
            _clean_contact_children(cur, old_ids)
        conn.commit()
    finally:
        conn.close()

# ── Health check (for k8s/Docker compose probes) ───────────────────────
@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint for container orchestration."""
    try:
        _db_rows('SELECT 1')
        db_ok = True
    except Exception:
        db_ok = False

    return jsonify({
        'status': 'healthy' if db_ok else 'degraded',
        'db_connected': db_ok,
        'version': '2.1.0'
    })

@app.route('/ready', methods=['GET'])
def readiness():
    """Readiness probe — verifies the DB answers."""
    try:
        _db_rows('SELECT 1')
        return jsonify({'status': 'ready'})
    except Exception as e:
        # Unauthenticated callers get no hostnames; the detail goes to the server log
        app.logger.warning('readiness check failed: %s', e)
        return jsonify({'status': 'not_ready', 'error': 'database unreachable'}), 503

# ── Server errors ──────────────────────────────────────────────────────

def _server_error(message, error=None):
    """A 500 for API callers: a short message plus an id that matches one server log line."""
    error_id = secrets.token_hex(4)
    app.logger.error('error id=%s path=%s', error_id, request.path, exc_info=error)
    return jsonify({'error': message, 'id': error_id}), 500

@app.errorhandler(InternalServerError)
def handle_internal_error(e):
    if not request.path.startswith('/api/'):
        return e
    # Flask has already logged the traceback for unhandled exceptions
    return _server_error('internal error')

# ── Static file serving ────────────────────────────────────────────────

@app.route('/', methods=['GET'])
def index():
    # The vintage desk rolodex is the only frontend
    return send_from_directory(VINTAGE_DIR, 'index.html')

@app.route('/vintage', methods=['GET'])
def vintage_redirect():
    return redirect('/vintage/', code=301)

@app.route('/vintage/', defaults={'path': 'index.html'}, methods=['GET'])
@app.route('/vintage/<path:path>', methods=['GET'])
def vintage(path):
    return send_from_directory(VINTAGE_DIR, path)

# ── Legacy endpoints (backward compat) ─────────────────────────────────

# ── Accounts ────────────────────────────────────────────────────────────

# Domain labels exclude '.', so the match is unambiguous and runs in linear time
_EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+$')

def _password_from(data):
    return data.get('password') if isinstance(data.get('password'), str) else ''

@app.route('/api/v1/auth/signup', methods=['POST'])
def api_signup():
    """Create an account and sign in. Anyone can sign up; each account sees only its own contacts."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'expected a JSON object'}), 400
    email = _text(data, 'email', 255).lower()
    password = _password_from(data)
    if not _EMAIL_RE.match(email):
        return jsonify({'error': 'enter a valid email address'}), 400
    if len(password) < 10:
        return jsonify({'error': 'password must be at least 10 characters'}), 400
    # Checked before any database work: an address that just created SIGNUP_LIMIT accounts waits
    if _login_locked(_signup_keys()):
        return jsonify({'error': 'too many accounts created from this address; try again in 15 minutes'}), 429

    uid = _new_id()
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (id, email, password_hash, created_at) VALUES (%s, %s, %s, %s)",
                (uid, email, generate_password_hash(password), datetime.now()))
        conn.commit()
    except psycopg2.IntegrityError:
        conn.rollback()
        return jsonify({'error': "Couldn't create an account with that email. If you already have one, sign in instead."}), 409
    finally:
        conn.close()

    _record_signup()
    session.clear()
    session.permanent = True
    session['uid'] = uid
    return jsonify({'email': email}), 201

# Sign-in throttling: failed passwords per email and per client IP. Five failures for one
# email, or twenty from one IP, lock that key for 15 minutes. Counts live in Postgres so every
# server instance sees the same lockouts.
LOGIN_WINDOW = '15 minutes'
LOGIN_LIMITS = {'email': 5, 'ip': 20}
# Sign-up throttling, same window and table. Sign-up is open to anyone and every account is
# a row in `users`, so without a limit a single script can fill the table from one address.
SIGNUP_LIMIT = 10

def _normalized_ip(value):
    """Parse one address, tolerating "[v6]", "host:port" and IPv4-mapped IPv6 forms."""
    value = (value or '').strip()
    if not value:
        return None
    if value.startswith('['):
        end = value.find(']')
        if end != -1:
            value = value[1:end]
    elif value.count(':') == 1 and '.' in value:
        value = value.rsplit(':', 1)[0]  # 203.0.113.9:443
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    # ::ffff:10.0.0.1 and 10.0.0.1 must share a bucket, and match the same network
    if address.version == 6 and address.ipv4_mapped:
        return address.ipv4_mapped
    return address

def _peer_may_set_forwarded_for():
    """True when the immediate peer is a proxy we are configured to believe."""
    if os.environ.get('VERCEL'):
        return True
    if _TRUSTED_PROXY_NETWORKS is None:
        return True
    if not _TRUSTED_PROXY_NETWORKS:
        return False
    peer = _normalized_ip(request.remote_addr)
    if peer is None:
        return False
    return any(peer in network for network in _TRUSTED_PROXY_NETWORKS)

def _client_ip():
    """The address the throttle counts against.

    X-Forwarded-For is read only when the peer is a configured proxy, and then right to
    left: the rightmost entry was appended by the peer we are talking to, while a proxy that
    appends (`$proxy_add_x_forwarded_for`) leaves any client-supplied value to its left.
    Reading the leftmost entry would let a client pick its own bucket through that proxy.
    Trusted hops are skipped and the first untrusted one is the client.
    """
    peer = _normalized_ip(request.remote_addr)
    peer_text = str(peer) if peer is not None else (request.remote_addr or 'unknown')
    if not _peer_may_set_forwarded_for():
        return peer_text
    hops = [h.strip() for h in request.headers.get('X-Forwarded-For', '').split(',') if h.strip()]
    if not hops:
        return peer_text
    if _TRUSTED_PROXY_NETWORKS is None:
        # Every peer is trusted, so no hop stands out as the client: the leftmost is it
        leftmost = _normalized_ip(hops[0])
        return str(leftmost) if leftmost is not None else peer_text
    for hop_text in reversed(hops):
        hop = _normalized_ip(hop_text)
        if hop is None:
            app.logger.warning('ignoring a malformed X-Forwarded-For hop')
            return peer_text
        if any(hop in network for network in _TRUSTED_PROXY_NETWORKS):
            continue
        return str(hop)
    return peer_text

def _login_keys(email):
    return [f'email:{email}', f'ip:{_client_ip()}']

def _login_locked(keys):
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM login_failures WHERE key = ANY(%s) AND locked_until > now()", (keys,))
            return cur.fetchone() is not None
    finally:
        conn.close()

def _bump_failure(cur, key, limit):
    """Count one attempt against `key`, starting a new count once the window has passed."""
    cur.execute(
        f"""
        INSERT INTO login_failures (key, failures, window_start, locked_until)
        VALUES (%s, 1, now(), CASE WHEN 1 >= %s THEN now() + interval '{LOGIN_WINDOW}' END)
        ON CONFLICT (key) DO UPDATE SET
          failures = CASE WHEN login_failures.window_start < now() - interval '{LOGIN_WINDOW}'
                          THEN 1 ELSE login_failures.failures + 1 END,
          window_start = CASE WHEN login_failures.window_start < now() - interval '{LOGIN_WINDOW}'
                              THEN now() ELSE login_failures.window_start END,
          locked_until = CASE WHEN (CASE WHEN login_failures.window_start < now() - interval '{LOGIN_WINDOW}'
                                         THEN 1 ELSE login_failures.failures + 1 END) >= %s
                              THEN now() + interval '{LOGIN_WINDOW}'
                              ELSE login_failures.locked_until END
        """,
        (key, limit, limit))

def _record_login_failure(keys):
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            for key, kind in zip(keys, ('email', 'ip')):
                _bump_failure(cur, key, LOGIN_LIMITS[kind])
            # Forget counters that are long finished, so the table stays small
            cur.execute("DELETE FROM login_failures WHERE window_start < now() - interval '1 day'")
        conn.commit()
    finally:
        conn.close()

def _signup_keys():
    return [f'signup-ip:{_client_ip()}']

def _record_signup():
    """Count one created account against the client address."""
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            _bump_failure(cur, _signup_keys()[0], SIGNUP_LIMIT)
        conn.commit()
    finally:
        conn.close()

def _clear_login_failures(keys):
    """A successful sign-in clears both keys it was counted against, the email and the IP.

    Clearing only the email left the IP counter to keep climbing, so a correct password
    from a shared address could still be locked out by other people's failures.

    The trade-off is deliberate: anyone holding one valid account can reset the per-IP
    counter by signing into it between attempts. The per-email limit (5) still caps guessing
    a single account, and counting per (email, IP) pair instead would be the next step if
    address-wide spray becomes a real problem. Note also that a locked IP returns 429 before
    the password is checked, so this only helps an address that is not already locked.
    """
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM login_failures WHERE key = ANY(%s)", (keys,))
        conn.commit()
    finally:
        conn.close()

@app.route('/api/v1/auth/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'expected a JSON object'}), 400
    email = _text(data, 'email', 255).lower()
    password = _password_from(data)
    keys = _login_keys(email)
    if _login_locked(keys):
        return jsonify({'error': 'too many failed sign-in attempts; try again in 15 minutes'}), 429

    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute("SELECT id, email, password_hash FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row or not check_password_hash(row['password_hash'], password):
        _record_login_failure(keys)
        return jsonify({'error': 'email or password is incorrect'}), 401

    _clear_login_failures(keys)
    session.clear()
    session.permanent = True
    session['uid'] = row['id']
    return jsonify({'email': row['email']})

@app.route('/api/v1/auth/logout', methods=['POST'])
def api_logout():
    session.clear()
    return jsonify({'status': 'ok'})

@app.route('/api/v1/auth/me', methods=['GET'])
def api_me():
    # Always 200: a signed-out visitor is a normal state, not an error, so the browser logs nothing
    uid = current_user_id()
    if not uid:
        return jsonify({'email': None})
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT email FROM users WHERE id = %s", (uid,))
            row = cur.fetchone()
    finally:
        conn.close()
    if not row:
        session.clear()
        return jsonify({'email': None})
    return jsonify({'email': row[0]})

@app.route('/get_contacts', methods=['GET'])
@login_required
def get_contacts():
    return jsonify(load_contacts(current_user_id()))

@app.route('/save_contacts', methods=['POST'])
@login_required
def save_contacts_legacy():
    data = request.get_json(silent=True)
    if not isinstance(data, list):
        return jsonify({'error': 'expected a JSON list of contacts'}), 400
    try:
        save_contacts([clean_contact(c) for c in data], current_user_id())
    except psycopg2.IntegrityError:
        return jsonify({'error': 'a contact id is repeated in the list or already in use'}), 409
    return jsonify({'status': 'ok', 'count': len(data)})

# ── API v1 endpoints ───────────────────────────────────────────────────

@app.route('/api/v1/contacts', methods=['GET'])
@login_required
def api_get_contacts():
    """Get the signed-in user's contacts. Supports ?search= and ?tag= filtering."""
    uid = current_user_id()
    search = request.args.get('search', '').strip().lower()
    tag_filter = request.args.get('tag', '').strip().lower()

    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            where, params = ['user_id = %s'], [uid]
            if tag_filter:
                # Tags keep their original case; match case-insensitively
                where.append(f"EXISTS (SELECT 1 FROM jsonb_array_elements_text({_TAGS_ARRAY}) t WHERE LOWER(t) = %s)")
                params.append(tag_filter)
            # Every word must appear in some field (name, phone, email, address, notes, tags, company, title)
            for term in search.split():
                where.append("LOWER(CONCAT_WS(' ', name, phone, email, address, notes, tags::text, company, title)) LIKE %s")
                # % and _ are LIKE wildcards; search for them literally
                params.append('%' + re.sub(r'([\\%_])', r'\\\1', term) + '%')
            cur.execute(f"SELECT * FROM contacts WHERE {' AND '.join(where)} ORDER BY created_at", params)
            rows = cur.fetchall()
    finally:
        conn.close()

    return jsonify([_row_to_dict(r) for r in rows])

@app.route('/api/v1/contacts', methods=['POST'])
@login_required
def api_add_contact():
    """Add a new contact."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not _text(data, 'name'):
        return jsonify({'error': 'name is required'}), 400
    now = datetime.now().isoformat()
    contact = {
        **_contact_fields(data, CONTACT_FIELDS),
        'id': _text(data, 'id', 255) or _new_id(),
        'createdAt': now,
        'updatedAt': now,
    }

    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            insert_contact(cur, contact, current_user_id())
        conn.commit()
    except psycopg2.IntegrityError:
        conn.rollback()
        return jsonify({'error': 'contact with this id already exists'}), 409
    finally:
        conn.close()

    return jsonify({'status': 'ok', 'contact': contact}), 201

@app.route('/api/v1/contacts/<contact_id>', methods=['PUT'])
@login_required
def api_update_contact(contact_id):
    """Update one of the signed-in user's contacts."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({'error': 'no data'}), 400
    if 'name' in data and not _text(data, 'name'):
        return jsonify({'error': 'name cannot be empty'}), 400
    values = _contact_fields(data, [f for f in CONTACT_FIELDS if f in data])
    if not values:
        return jsonify({'error': 'no fields to update'}), 400

    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            row = _update_contact(cur, contact_id, current_user_id(), values)
            if not row:
                return jsonify({'error': 'contact not found'}), 404
        conn.commit()
    finally:
        conn.close()

    return jsonify({'status': 'ok', 'contact': _row_to_dict(row)})

@app.route('/api/v1/contacts/<contact_id>', methods=['DELETE'])
@login_required
def api_delete_contact(contact_id):
    """Delete one of the signed-in user's contacts, with its reminders and activity."""
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM contacts WHERE id = %s AND user_id = %s", (contact_id, current_user_id()))
            _clean_contact_children(cur, [contact_id])
        conn.commit()
    finally:
        conn.close()
    return jsonify({'status': 'ok'})

@app.route('/api/v1/bulk', methods=['POST'])
@login_required
def api_bulk():
    """Bulk operations on the signed-in user's contacts: delete, tag, untag, export."""
    uid = current_user_id()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'expected a JSON object'}), 400
    action = data.get('action', '')
    ids = data.get('ids', [])
    if not ids or not isinstance(ids, list):
        return jsonify({'error': 'no contact IDs provided'}), 400
    if not _is_text_list(ids):
        return jsonify({'error': 'ids must be a list of contact IDs'}), 400
    tag = _text(data, 'tag')
    if action in ('tag', 'untag') and not tag:
        return jsonify({'error': 'tag required'}), 400

    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            if action == 'delete':
                cur.execute("DELETE FROM contacts WHERE id = ANY(%s) AND user_id = %s", (ids, uid))
                deleted = cur.rowcount
                _clean_contact_children(cur, ids)
                conn.commit()
                return jsonify({'status': 'ok', 'deleted': deleted})

            elif action == 'tag':
                cur.execute(
                    f"""
                    UPDATE contacts
                    SET tags = (
                        SELECT jsonb_agg(DISTINCT x)
                        FROM jsonb_array_elements({_TAGS_ARRAY} || %s) x
                    ),
                    updated_at = %s
                    WHERE id = ANY(%s) AND user_id = %s
                    """,
                    (json.dumps([tag]), datetime.now(), ids, uid)
                )
                conn.commit()
                return jsonify({'status': 'ok', 'tagged': tag})

            elif action == 'untag':
                cur.execute(
                    f"""
                    UPDATE contacts
                    SET tags = COALESCE((
                        SELECT jsonb_agg(x)
                        FROM jsonb_array_elements({_TAGS_ARRAY}) x
                        WHERE x != %s::jsonb
                    ), '[]'::jsonb),
                    updated_at = %s
                    WHERE id = ANY(%s) AND user_id = %s
                    """,
                    (json.dumps(tag), datetime.now(), ids, uid)
                )
                conn.commit()
                return jsonify({'status': 'ok', 'untagged': tag})

            elif action == 'export':
                fmt = data.get('format', 'json')
                if fmt == 'vcf':
                    fmt = 'vcard'
                if fmt not in ('json', 'csv', 'vcard'):
                    return jsonify({'error': 'unknown export format; use json, csv, vcard or vcf'}), 400
                cur.execute(
                    "SELECT * FROM contacts WHERE id = ANY(%s) AND user_id = %s",
                    (ids, uid)
                )
                selected = [_row_to_dict(r) for r in cur.fetchall()]
                if fmt == 'csv':
                    return export_csv(selected)
                if fmt == 'vcard':
                    return export_vcard(selected)
                return jsonify(selected)

            else:
                return jsonify({'error': 'unknown action'}), 400
    finally:
        conn.close()

# ── Duplicate detection ────────────────────────────────────────────────

def _first_names_compatible(a_name, b_name):
    """False when both contacts have clearly different first names (e.g. a family sharing an email).
    "Josh" vs "Joshua" counts as compatible; single-word names can't be compared, so they are too."""
    a_words = (a_name or '').lower().split()
    b_words = (b_name or '').lower().split()
    if len(a_words) < 2 or len(b_words) < 2:
        return True
    a_first, b_first = a_words[0], b_words[0]
    return a_first.startswith(b_first) or b_first.startswith(a_first)

DUPLICATE_THRESHOLD = 0.7

def _field(contact, key):
    """A contact field as a stripped string; null or non-string values (e.g. from a JSON import) become ''."""
    value = contact.get(key)
    return str(value).strip() if value is not None else ''

def _shared_email(a, b):
    a_email = _field(a, 'email').lower()
    return bool(a_email) and a_email == _field(b, 'email').lower()

def _shared_phone(a, b):
    a_phone = re.sub(r'\D', '', _field(a, 'phone'))
    return bool(a_phone) and a_phone == re.sub(r'\D', '', _field(b, 'phone'))

def _match_contacts(a, b):
    """How likely two contacts are the same person: (score, reasons)."""
    score = 0.0
    reasons = []

    # Name similarity (simple Jaccard on words)
    a_words = set(_field(a, 'name').lower().split())
    b_words = set(_field(b, 'name').lower().split())
    if a_words and b_words:
        jaccard = len(a_words & b_words) / len(a_words | b_words)
        if jaccard > 0.5:
            score = max(score, jaccard)
            reasons.append(f"name: {jaccard:.0%}")

    # A shared email or phone only means a duplicate if the names could be the same person
    if _first_names_compatible(a.get('name'), b.get('name')):
        if _shared_email(a, b):
            score = max(score, 1.0)
            reasons.append("email match")
        if _shared_phone(a, b):
            score = max(score, 0.95)
            reasons.append("phone match")

    return score, reasons

@app.route('/api/v1/duplicates', methods=['GET'])
@login_required
def api_duplicates():
    """Detect potential duplicate contacts using fuzzy name/email/phone matching."""
    try:
        threshold = float(request.args.get('threshold', str(DUPLICATE_THRESHOLD)))
    except ValueError:
        return jsonify({'error': 'threshold must be a number'}), 400
    contacts = load_contacts(current_user_id())
    duplicates = []

    for i, a in enumerate(contacts):
        for b in contacts[i+1:]:
            score, reasons = _match_contacts(a, b)
            if score >= threshold:
                duplicates.append({
                    'score': round(score, 2),
                    'reasons': reasons,
                    'contacts': [a, b]
                })

    duplicates.sort(key=lambda x: -x['score'])
    return jsonify(duplicates)

# ── Import/Export ──────────────────────────────────────────────────────

def _csv_value(row, *names):
    """First present CSV column among `names`, stripped. Short rows leave trailing columns as None."""
    for name in names:
        value = row.get(name)
        if value is not None:
            return value.strip()
    return ''

def _read_import_file():
    """Parse the uploaded JSON, CSV or vCard file into contact dicts, or raise BadInput."""
    file = request.files.get('file')
    if not file:
        raise BadInput('no file provided')
    filename = file.filename.lower()
    # utf-8-sig drops the BOM that Excel adds to CSV files, so the first header still reads "name"
    content = file.read().decode('utf-8-sig', errors='replace')
    imported = []

    if filename.endswith('.json'):
        try:
            data = json.loads(content)
        except (ValueError, RecursionError) as e:
            raise BadInput(f'invalid JSON: {e}') from None
        if isinstance(data, dict):
            data = data.get('contacts')
        if isinstance(data, list):
            imported = [c for c in data if isinstance(c, dict)]

    elif filename.endswith('.csv'):
        try:
            table = list(csv.DictReader(io.StringIO(content)))
        except csv.Error as e:
            raise BadInput(f'invalid CSV: {e}') from None
        for row in table:
            contact = {
                'id': _new_id(),
                'name': _csv_value(row, 'name', 'Name', 'NAME'),
                'phone': _csv_value(row, 'phone', 'Phone', 'PHONE'),
                'email': _csv_value(row, 'email', 'Email', 'EMAIL'),
                'address': _csv_value(row, 'address', 'Address', 'ADDRESS'),
                'tags': [t.strip() for t in _csv_value(row, 'tags', 'Tags').split(',') if t.strip()],
                'notes': _csv_value(row, 'notes', 'Notes'),
                'avatar': '',
                'birthday': _csv_value(row, 'birthday', 'Birthday'),
                'social': {},
                'linked_contacts': [],
                'company': _csv_value(row, 'company', 'Company'),
                'title': _csv_value(row, 'title', 'Title'),
                'createdAt': datetime.now().isoformat(),
                'updatedAt': datetime.now().isoformat()
            }
            if contact['name']:
                imported.append(contact)

    elif filename.endswith('.vcf'):
        imported = parse_vcard(content)

    if not imported:
        raise BadInput('no valid contacts found in file')
    return [clean_contact(c) for c in imported]

def _already_filed(known, c):
    """Why an imported contact is one we already have, or '' when it should be imported.

    People share phones, so a phone counts only with the same name. A shared email counts unless
    the first names clearly differ."""
    name, known_name = (_field(x, 'name').lower().split() for x in (c, known))
    if _shared_email(known, c) and _first_names_compatible(_field(c, 'name'), _field(known, 'name')):
        return 'same email'
    if _shared_phone(known, c) and (name == known_name or not name):
        return 'same name and phone' if name else 'same phone'
    return ''

def _plan_import(known, imported):
    """Classify each parsed contact against the user's existing contacts, without writing anything.

    A contact is skipped when its id exists or _already_filed() matches it to a known contact. Other
    likely matches are 'possible' and still imported. Each kept contact joins the known set, so
    duplicates within the file are caught too.
    Returns (rows, to_add): one row per parsed contact, and the contacts to insert."""
    known = list(known)
    known_ids = {k.get('id') for k in known}
    rows = []
    to_add = []
    for c in imported:
        row = {'name': _field(c, 'name'), 'email': _field(c, 'email'), 'phone': _field(c, 'phone'),
               'status': 'new', 'reason': ''}
        same = next((k for k in known if _already_filed(k, c)), None)
        if c['id'] in known_ids:
            row.update(status='skipped', reason='already in your contacts')
        elif same:
            row.update(status='skipped', reason=f"{_already_filed(same, c)} as {_field(same, 'name') or 'an existing contact'}")
        else:
            similar = next((k for k in known if _match_contacts(k, c)[0] >= DUPLICATE_THRESHOLD), None)
            if similar:
                why = 'same phone as' if _shared_phone(similar, c) else 'similar name to'
                row.update(status='possible', reason=f"{why} {_field(similar, 'name') or 'an existing contact'}")
            known.append(c)
            known_ids.add(c['id'])
            to_add.append(c)
        rows.append(row)
    return rows, to_add

def _import_counts(rows):
    counts = {'total': len(rows), 'new': 0, 'possible': 0, 'skipped': 0}
    for row in rows:
        counts[row['status']] += 1
    return counts

@app.route('/api/v1/import/preview', methods=['POST'])
@login_required
def api_import_preview():
    """Show what an import would do, without writing anything."""
    rows, _ = _plan_import(load_contacts(current_user_id()), _read_import_file())
    return jsonify({'rows': rows, 'counts': _import_counts(rows)})

@app.route('/api/v1/import', methods=['POST'])
@login_required
def api_import():
    """Import contacts from JSON, CSV, or vCard format."""
    imported = _read_import_file()
    uid = current_user_id()
    rows, to_add = _plan_import(load_contacts(uid), imported)
    counts = _import_counts(rows)

    # An id held by another account is replaced with a fresh one so the import never touches their data.
    new_count = 0
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            if to_add:
                cur.execute("SELECT id FROM contacts WHERE id = ANY(%s)", ([c['id'] for c in to_add],))
                taken_ids = {r[0] for r in cur.fetchall()}
                for c in to_add:
                    if c['id'] in taken_ids:
                        c['id'] = _new_id()
                    insert_contact(cur, c, uid)
                    new_count += 1
        conn.commit()
    except BadInput:
        raise  # nothing was committed; the message names the contact to fix
    except Exception as e:
        conn.rollback()
        return _server_error('import failed; try again', e)
    finally:
        conn.close()

    return jsonify({
        'status': 'ok',
        'imported': len(imported),
        'new': new_count,
        'skipped_duplicates': counts['skipped'],
        'possible_duplicates': counts['possible'],
    })


def _vcard_text(value):
    """Escape a text value for a vCard line."""
    value = value.replace('\\', '\\\\').replace(',', '\\,').replace(';', '\\;')
    return re.sub(r'\r\n|\r|\n', r'\\n', value)

def _vcard_plain(value):
    """Undo _vcard_text()."""
    return re.sub(r'\\(.)', lambda m: '\n' if m[1] in 'nN' else m[1], value).strip()

def _vcard_parts(value):
    """Split a vCard value on its unescaped semicolons and unescape each part."""
    # `.?` also accepts a lone trailing backslash; without it such a line takes quadratic time
    return [_vcard_plain(p) for p in re.findall(r'((?:\\.?|[^\\;])*)(?:;|$)', value)]

def parse_vcard(content):
    """Basic vCard 3.0/4.0 parser."""
    contacts = []
    current = None
    # A line break followed by one space or tab only folds a long line; the rest is the value
    for line in re.sub(r'\r?\n[ \t]', '', content).split('\n'):
        # [group.]PROPERTY[;PARAMS]:value, for example item1.TEL;TYPE=CELL:1234567890
        head, _, val = line.partition(':')
        prop = head.split(';')[0].rpartition('.')[2].strip().upper()
        val = val.strip()
        if not val:
            continue
        if prop == 'BEGIN' and val.upper() == 'VCARD':
            current = {
                'id': _new_id(),
                'name': '', 'phone': '', 'email': '', 'address': '',
                'tags': [], 'notes': '', 'avatar': '', 'birthday': '',
                'social': {}, 'linked_contacts': [], 'company': '', 'title': '',
                'createdAt': datetime.now().isoformat(),
                'updatedAt': datetime.now().isoformat(),
            }
        elif not current:
            continue
        elif prop == 'END':
            if current['name']:
                contacts.append(current)
            current = None
        elif prop == 'FN':
            current['name'] = _vcard_plain(val)
        elif prop == 'N' and not current['name']:
            # N:Family;Given;Middle;Prefix;Suffix — use Given Family
            family, given = (_vcard_parts(val) + [''])[:2]
            current['name'] = f"{given} {family}".strip()
        elif prop == 'ORG' and not current['company']:
            # ORG:Company;Department — the first component is the company
            current['company'] = _vcard_parts(val)[0]
        elif prop == 'ADR' and not current['address']:
            # Skip the post office box and extended address; the rest is street to country
            current['address'] = ' '.join(filter(None, _vcard_parts(val)[2:7]))
        elif prop == 'NOTE':
            current['notes'] = f"{current['notes']} {_vcard_plain(val)}".strip()
        elif prop == 'TITLE' and not current['title']:
            current['title'] = _vcard_plain(val)
        else:
            field = {'TEL': 'phone', 'EMAIL': 'email', 'BDAY': 'birthday', 'URL': 'avatar'}.get(prop)
            if field and not current[field]:
                current[field] = val

    return contacts


def export_csv(contacts):
    """Export selected contacts as CSV."""
    output = io.StringIO()
    fieldnames = ['name', 'company', 'title', 'phone', 'email', 'address', 'tags', 'notes', 'birthday']
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()
    for c in contacts:
        writer.writerow({
            'name': c.get('name',''),
            'company': c.get('company',''),
            'title': c.get('title',''),
            'phone': c.get('phone',''),
            'email': c.get('email',''),
            'address': c.get('address',''),
            'tags': ', '.join(c.get('tags',[]) or []),
            'notes': c.get('notes',''),
            'birthday': c.get('birthday','')
        })
    mem = io.BytesIO(output.getvalue().encode('utf-8'))
    return send_file(mem, mimetype='text/csv', as_attachment=True,
                     download_name='rolodex_contacts.csv')


def export_vcard(contacts):
    """Export selected contacts as vCard 3.0."""
    lines = []
    for c in contacts:
        lines.append('BEGIN:VCARD')
        lines.append('VERSION:3.0')
        lines.append(f"FN:{_vcard_text(c['name'])}")
        if c.get('company'):
            lines.append(f"ORG:{_vcard_text(c['company'])}")
        if c.get('title'):
            lines.append(f"TITLE:{_vcard_text(c['title'])}")
        # Phone, email and birthday are not free text, so only a line break could damage the file
        for prop, field in (('TEL', 'phone'), ('EMAIL', 'email')):
            if c.get(field):
                lines.append(f"{prop}:{' '.join(c[field].split())}")
        if c.get('address'):
            # ADR components: post office box; extended; street; locality; region; postal code; country.
            # The flat stored address goes in the street component so other address books keep it.
            lines.append(f"ADR:;;{_vcard_text(c['address'])};;;;")
        if c.get('birthday'):
            lines.append(f"BDAY:{' '.join(c['birthday'].split())}")
        if c.get('notes'):
            lines.append(f"NOTE:{_vcard_text(c['notes'])}")
        lines.append('END:VCARD')
        lines.append('')

    lines = [part for line in lines for part in _fold_vcard_line(line)]
    mem = io.BytesIO('\r\n'.join(lines).encode('utf-8'))
    return send_file(mem, mimetype='text/vcard', as_attachment=True,
                     download_name='rolodex_contacts.vcf')

def _fold_vcard_line(line):
    """Fold a content line to 75 octets as vCard 3.0 requires; continuation lines start with a space."""
    if len(line.encode('utf-8')) <= 75:
        return [line]
    folded, current, current_octets = [], line[0], len(line[0].encode('utf-8'))
    for ch in line[1:]:
        octets = len(ch.encode('utf-8'))
        limit = 74 if folded else 75  # continuation lines carry a leading space
        if current_octets + octets > limit:
            folded.append(current)
            current, current_octets = ' ' + ch, 1 + octets
        else:
            current += ch
            current_octets += octets
    if current.strip():
        folded.append(current)
    return folded

# ── Tags discovery ──────────────────────────────────────────────────────

@app.route('/api/v1/tags', methods=['GET'])
@login_required
def api_tags():
    """Get all unique tags across contacts."""
    conn = get_db_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SELECT {_TAGS_ARRAY} FROM contacts WHERE user_id = %s", (current_user_id(),))
            all_tags = {}
            for (tags,) in cur.fetchall():
                for tag in tags:
                    tag = tag.strip() if isinstance(tag, str) else ''
                    if tag:
                        all_tags[tag] = all_tags.get(tag, 0) + 1
            # Sort by frequency desc, then alphabetically
            sorted_tags = sorted(all_tags.items(), key=lambda x: (-x[1], x[0]))
            return jsonify([{'name': t, 'count': c} for t, c in sorted_tags])
    finally:
        conn.close()


# ── Merge ──────────────────────────────────────────────────────────────

# Contact fields a merge may touch; /api/v1/merge silently drops anything else (including id)
MERGEABLE_FIELDS = ['name', 'phone', 'email', 'address', 'tags', 'notes', 'avatar',
                    'birthday', 'social', 'linked_contacts', 'company', 'title']

@app.route('/api/v1/merge', methods=['POST'])
@login_required
def api_merge():
    """Merge two contacts: keep all data from primary, overwrite with secondary's non-empty fields, then delete secondary."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get('primary_id') or not data.get('secondary_id'):
        return jsonify({'error': 'primary_id and secondary_id required'}), 400
    primary_id, secondary_id = data['primary_id'], data['secondary_id']
    if not _is_text_list([primary_id, secondary_id]):
        return jsonify({'error': 'primary_id and secondary_id must be contact IDs'}), 400
    if primary_id == secondary_id:
        # Merging a contact into itself would delete it
        return jsonify({'error': 'cannot merge a contact with itself'}), 400
    fields = MERGEABLE_FIELDS if data.get('fields') is None else data['fields']
    if not isinstance(fields, list):
        return jsonify({'error': 'fields must be a list of field names'}), 400

    uid = current_user_id()
    # One transaction over only the rows involved: a failure leaves everything as it was, and
    # contacts added or edited elsewhere during the merge are not touched.
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT * FROM contacts WHERE user_id = %s AND id = ANY(%s) ORDER BY id FOR UPDATE",
                (uid, [primary_id, secondary_id]))
            found = {r['id']: _row_to_dict(r) for r in cur.fetchall()}
            if len(found) < 2:
                return jsonify({'error': 'one or both contacts not found'}), 404
            values = _merged_values(found[primary_id], found[secondary_id], fields, bool(data.get('keep_existing')))
            row = _update_contact(cur, primary_id, uid, values)

            # Move the secondary's reminders and activity to the primary before it is removed
            for table in ('reminders', 'activities'):
                cur.execute(f"UPDATE {table} SET contact_id = %s WHERE contact_id = %s", (primary_id, secondary_id))
            cur.execute("DELETE FROM contacts WHERE id = %s AND user_id = %s", (secondary_id, uid))
            # Contacts linked to the secondary now link to the primary, once
            cur.execute(
                """
                UPDATE contacts
                SET linked_contacts = (linked_contacts - %s) ||
                    CASE WHEN linked_contacts ? %s THEN '[]'::jsonb ELSE %s::jsonb END
                WHERE user_id = %s AND jsonb_typeof(linked_contacts) = 'array' AND linked_contacts ? %s
                """,
                (secondary_id, primary_id, json.dumps([primary_id]), uid, secondary_id))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'status': 'ok', 'contact': _row_to_dict(row)})

def _merged_values(primary, secondary, fields, keep_existing):
    """The primary's new field values after taking `fields` from the secondary."""
    # By default secondary's non-empty values win for specified fields.
    # keep_existing: primary's values win and secondary only fills blanks (notes are appended).
    values = {}
    links = primary['linked_contacts']
    for field in [f for f in MERGEABLE_FIELDS if f in fields]:
        if field == 'tags':
            # Merge tags from both, deduplicate
            values['tags'] = list(dict.fromkeys(primary['tags'] + secondary['tags']))
        elif field == 'social':
            first, last = (secondary, primary) if keep_existing else (primary, secondary)
            values['social'] = {**first['social'], **last['social']}
        elif field == 'linked_contacts':
            links = list(dict.fromkeys(links + secondary['linked_contacts']))
        else:
            old, new = primary.get(field), secondary.get(field)
            if keep_existing and old:
                if field == 'notes' and new and new != old:
                    values['notes'] = f'{old}\n\n{new}'
            elif new:
                values[field] = new
    # The survivor must link neither to the removed contact nor to itself
    values['linked_contacts'] = [cid for cid in links if cid not in (primary['id'], secondary['id'])]
    return values


# ── Reminders and activity log (per contact) ───────────────────────────

def _db_rows(sql, params=()):
    """Run one statement, commit, and return any returned rows as dicts with ISO timestamps."""
    conn = get_db_conn()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        conn.commit()
    finally:
        conn.close()
    for r in rows:
        if isinstance(r.get('created_at'), datetime):
            r['created_at'] = r['created_at'].isoformat()
    return rows

@app.route('/api/v1/reminders', methods=['GET'])
@login_required
def api_open_reminders():
    """Every reminder still to do, across the signed-in user's contacts."""
    rows = _db_rows(
        "SELECT r.id, r.contact_id, r.title, r.description, r.due_date, r.completed, r.created_at "
        "FROM reminders r JOIN contacts c ON c.id = r.contact_id "
        "WHERE c.user_id = %s AND r.completed IS NOT TRUE "
        "ORDER BY r.due_date, r.created_at",
        (current_user_id(),))
    return jsonify({'reminders': rows})

@app.route('/api/v1/contacts/<contact_id>/reminders', methods=['GET'])
@login_required
def api_get_reminders(contact_id):
    rows = _db_rows(
        "SELECT r.id, r.contact_id, r.title, r.description, r.due_date, r.completed, r.created_at "
        "FROM reminders r JOIN contacts c ON c.id = r.contact_id "
        "WHERE r.contact_id = %s AND c.user_id = %s "
        "ORDER BY r.completed, r.due_date, r.created_at",
        (contact_id, current_user_id()))
    return jsonify({'reminders': rows})

@app.route('/api/v1/contacts/<contact_id>/reminders', methods=['POST'])
@login_required
def api_add_reminder(contact_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not _text(data, 'title', 255) or not _date_text(data, 'due_date'):
        return jsonify({'error': 'title and due_date are required'}), 400
    # The WHERE clause only matches a contact the signed-in user owns, so others return no row
    rows = _db_rows(
        "INSERT INTO reminders (id, contact_id, title, description, due_date, completed, created_at) "
        "SELECT %s, id, %s, %s, %s, FALSE, %s FROM contacts WHERE id = %s AND user_id = %s "
        "RETURNING id, contact_id, title, description, due_date, completed, created_at",
        (_new_id(), _text(data, 'title'), _text(data, 'description'), _text(data, 'due_date'),
         datetime.now(), contact_id, current_user_id()))
    if not rows:
        return jsonify({'error': 'contact not found'}), 404
    return jsonify(rows[0]), 201

@app.route('/api/v1/reminders/<reminder_id>/complete', methods=['POST'])
@login_required
def api_complete_reminder(reminder_id):
    rows = _db_rows(
        "UPDATE reminders SET completed = TRUE WHERE id = %s "
        "AND contact_id IN (SELECT id FROM contacts WHERE user_id = %s) "
        "RETURNING id, contact_id, title, description, due_date, completed, created_at",
        (reminder_id, current_user_id()))
    if not rows:
        return jsonify({'error': 'reminder not found'}), 404
    return jsonify(rows[0])

@app.route('/api/v1/reminders/<reminder_id>', methods=['DELETE'])
@login_required
def api_delete_reminder(reminder_id):
    rows = _db_rows(
        "DELETE FROM reminders WHERE id = %s "
        "AND contact_id IN (SELECT id FROM contacts WHERE user_id = %s) RETURNING id",
        (reminder_id, current_user_id()))
    if not rows:
        return jsonify({'error': 'reminder not found'}), 404
    return jsonify({'status': 'ok'})

@app.route('/api/v1/contacts/<contact_id>/activities', methods=['GET'])
@login_required
def api_get_activities(contact_id):
    rows = _db_rows(
        "SELECT a.id, a.contact_id, a.type, a.subject, a.notes, a.timestamp, a.created_at "
        "FROM activities a JOIN contacts c ON c.id = a.contact_id "
        "WHERE a.contact_id = %s AND c.user_id = %s "
        "ORDER BY a.timestamp DESC, a.created_at DESC",
        (contact_id, current_user_id()))
    return jsonify({'activities': rows})

@app.route('/api/v1/contacts/<contact_id>/activities', methods=['POST'])
@login_required
def api_add_activity(contact_id):
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not _text(data, 'type', 50) or not _text(data, 'subject', 255):
        return jsonify({'error': 'type and subject are required'}), 400
    rows = _db_rows(
        "INSERT INTO activities (id, contact_id, type, subject, notes, timestamp, created_at) "
        "SELECT %s, id, %s, %s, %s, %s, %s FROM contacts WHERE id = %s AND user_id = %s "
        "RETURNING id, contact_id, type, subject, notes, timestamp, created_at",
        (_new_id(), _text(data, 'type'), _text(data, 'subject'), _text(data, 'notes'),
         _date_text(data, 'timestamp') or datetime.now().isoformat(), datetime.now(), contact_id, current_user_id()))
    if not rows:
        return jsonify({'error': 'contact not found'}), 404
    return jsonify(rows[0]), 201


# ── Run ─────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    app.run(host=HOST, port=PORT, debug=DEBUG)
