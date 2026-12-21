"""
Logins for BPV Manager (owner, office) and for the staff page (one employee each).

Why (the user, 2026-12-21): BPV Manager had no login, so anyone holding its
address, or the server's, could open vouchers, cheques and salaries.

How it works:
  - A login is a random token in an httpOnly cookie. Both websites send /api
    through their own address (a Vercel rewrite), so the browser attaches it to
    every call by itself: page data, photos, PDFs, downloads.
  - Only hashes are stored: of the password (werkzeug scrypt), of the session
    token and of the one-time set-up link. Nobody, the owner included, ever
    sees or types someone else's password.
  - Roles: 'owner' (everything + /users), 'office' (everything else), 'staff'
    (only /api/me, only their own employee record).
  - The gate itself is in api.py (_login_gate) and is closed by default.
  - app_settings.login_required is the master switch. It is read from the
    database, so it can be turned off in seconds without a deploy
    (execution/manage_logins.py).

Tables: app_users, app_sessions, app_settings (execution/migrate_logins.py).
See directives/logins_and_staff_page.md.
"""
import hashlib
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from psycopg2 import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

import db

SESSION_DAYS = 30
SETUP_HOURS = 72
MIN_PASSWORD = 8
MAX_PASSWORD = 200
MAX_FAILS = 8
LOCK_MINUTES = 15
CACHE_SECONDS = 60          # a session is re-read from the database this often
SETTING_SECONDS = 20

_WRONG = 'The name or password is not right.'
_LOCKED = f'Too many wrong tries. Wait {LOCK_MINUTES} minutes and try again.'
_USERNAME = re.compile(r'^[a-z0-9][a-z0-9._-]{2,29}$')

_cache, _cache_lock = {}, threading.Lock()      # token hash -> (user, good until)
_setting = [None, 0.0]                          # login_required, good until
_unknown = {}                                   # wrong tries on names that don't exist: name -> [n, since]
_tickets = {}                                   # hash -> (user, good until): one slow call straight to the server
_dummy_hash = generate_password_hash(secrets.token_urlsafe(16))


class AuthError(ValueError):
    """Safe to show to the person."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _hash(token):
    return hashlib.sha256((token or '').encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc)


def _public(u):
    return {'id': u['id'], 'username': u['username'], 'name': u['name'], 'role': u['role'],
            'employeeId': u['employee_id'], 'language': u['language']}


# ---------------------------------------------------------------------------
# The master switch
# ---------------------------------------------------------------------------

def login_required():
    """Is BPV Manager closed to people who are not logged in? A failed read
    raises (the request fails) rather than letting anyone in."""
    value, until = _setting
    if value is None or time.time() > until:
        row = db.q_one("SELECT value FROM app_settings WHERE key = 'login_required'")
        value = True if row is None else bool(row['value'])
        _setting[:] = [value, time.time() + SETTING_SECONDS]
    return value


def set_login_required(on):
    if on and not db.q_one("""SELECT 1 FROM app_users WHERE role = 'owner' AND active
                              AND password_hash IS NOT NULL"""):
        raise AuthError('Nobody could get in: no owner has chosen a password yet.')
    db.execute("""INSERT INTO app_settings (key, value) VALUES ('login_required', %s::jsonb)
                  ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
               ('true' if on else 'false',))
    _setting[:] = [None, 0.0]


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def _forget(user_id=None, token_hash=None):
    with _cache_lock:
        if token_hash:
            _cache.pop(token_hash, None)
        if user_id is not None:
            for k in [k for k, (u, _) in _cache.items() if u['id'] == user_id]:
                del _cache[k]


def start_session(user_id, *, minutes=None):
    """-> the token for the cookie. minutes: a short one, for scripts."""
    token = secrets.token_urlsafe(32)
    life = timedelta(minutes=minutes) if minutes else timedelta(days=SESSION_DAYS)
    db.execute("DELETE FROM app_sessions WHERE expires_at < now()")
    db.execute("INSERT INTO app_sessions (token_hash, user_id, expires_at) VALUES (%s, %s, %s)",
               (_hash(token), user_id, _now() + life))
    return token


def user_of(token):
    """Who a session cookie belongs to, or None."""
    if not token:
        return None
    h = _hash(token)
    with _cache_lock:
        hit = _cache.get(h)
    if hit and time.time() < hit[1]:
        return hit[0]
    row = db.q_one("""SELECT u.*, s.expires_at FROM app_sessions s JOIN app_users u ON u.id = s.user_id
                      WHERE s.token_hash = %s AND s.expires_at > now() AND u.active""", (h,))
    if row is None:
        _forget(token_hash=h)
        return None
    user = _public(row)
    with _cache_lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[h] = (user, time.time() + CACHE_SECONDS)
    return user


def link_owner(token):
    """The employee whose personal link this is, once they have chosen a password: from
    then on the link alone opens nothing (the user's decision, 2026-12-21). None when the
    person has no login (Shanawaz) or has not chosen a password yet, so nobody misses a
    check-in. A login that is switched off keeps its link closed."""
    row = db.q_one("""SELECT e.id FROM employees e JOIN app_users u ON u.employee_id = e.id
                      WHERE e.checkin_token = %s AND u.password_hash IS NOT NULL""", (str(token or ''),))
    return row['id'] if row else None


def extend(token):
    """Used by the page when it opens: 30 more days from today. Short script
    sessions are left to run out."""
    db.execute("""UPDATE app_sessions SET expires_at = %s
                  WHERE token_hash = %s AND expires_at > created_at + interval '1 day'""",
               (_now() + timedelta(days=SESSION_DAYS), _hash(token)))


def end_session(token):
    if token:
        db.execute("DELETE FROM app_sessions WHERE token_hash = %s", (_hash(token),))
        _forget(token_hash=_hash(token))


def end_all(user_id):
    db.execute("DELETE FROM app_sessions WHERE user_id = %s", (user_id,))
    _forget(user_id=user_id)


def make_ticket(user):
    """One pass for one slow AI call. The websites reach the server through Vercel,
    which gives up after 120 seconds; those few calls go straight to the server,
    where the login cookie is not sent."""
    now = time.time()
    token = secrets.token_urlsafe(32)
    with _cache_lock:
        for k in [k for k, (_, until) in _tickets.items() if until < now]:
            del _tickets[k]
        _tickets[_hash(token)] = (user, now + 120)
    return token


def use_ticket(token):
    with _cache_lock:
        user, until = _tickets.pop(_hash(token), (None, 0))
    return user if time.time() < until else None


def script_session():
    """A 30-minute session for our own scripts that call the live API (they
    already hold the database password). None while no owner exists."""
    row = db.q_one("SELECT id FROM app_users WHERE role = 'owner' AND active ORDER BY id LIMIT 1")
    return start_session(row['id'], minutes=30) if row else None


# ---------------------------------------------------------------------------
# Logging in
# ---------------------------------------------------------------------------

def _unknown_try(username):
    """Names that don't exist lock the same way, so the reply never tells which names are real."""
    if len(_unknown) > 2000:
        _unknown.clear()
    n, since = _unknown.get(username, (0, time.time()))
    if time.time() - since > LOCK_MINUTES * 60:
        n, since = 0, time.time()
    _unknown[username] = (n + 1, since)
    return n >= MAX_FAILS


def login(username, password, app):
    """-> (user, token). app: 'office' (BPV Manager) or 'staff' (the staff page)."""
    username = str(username or '').strip().lower()[:60]
    password = str(password or '')[:MAX_PASSWORD + 1]
    row = db.q_one("SELECT * FROM app_users WHERE username = %s", (username,))
    if row is None or not row['active'] or not row['password_hash']:
        check_password_hash(_dummy_hash, password)      # same time as a real check
        raise AuthError(_LOCKED if _unknown_try(username) else _WRONG, 401)
    if row['locked_until'] and row['locked_until'] > _now():
        raise AuthError(_LOCKED, 401)
    if not check_password_hash(row['password_hash'], password):
        db.execute("""UPDATE app_users SET
                        failed_count = CASE WHEN failed_count + 1 >= %s THEN 0 ELSE failed_count + 1 END,
                        locked_until = CASE WHEN failed_count + 1 >= %s
                                            THEN now() + make_interval(mins => %s) ELSE locked_until END
                      WHERE id = %s""", (MAX_FAILS, MAX_FAILS, LOCK_MINUTES, row['id']))
        raise AuthError(_WRONG, 401)
    if (row['role'] == 'staff') != (app == 'staff'):
        raise AuthError('This login is for the staff page, not BPV Manager.' if row['role'] == 'staff'
                        else 'This login is for BPV Manager, not the staff page.', 403)
    db.execute("UPDATE app_users SET failed_count = 0, locked_until = NULL, last_login_at = now() WHERE id = %s",
               (row['id'],))
    return _public(row), start_session(row['id'])


def _check_password(password):
    password = str(password or '')
    if len(password) < MIN_PASSWORD:
        raise AuthError(f'Use at least {MIN_PASSWORD} characters.')
    if len(password) > MAX_PASSWORD:
        raise AuthError('That password is too long.')
    if len(set(password)) < 4:
        raise AuthError('That password is too easy to guess.')
    return password


def setup_info(token):
    """Who a one-time link is for, or None (used, expired, or switched off)."""
    if not token:
        return None
    row = db.q_one("""SELECT * FROM app_users WHERE setup_hash = %s AND setup_expires > now() AND active""",
                   (_hash(token),))
    return _public(row) if row else None


def finish_setup(token, password):
    """Set the password from a one-time link and log them in. The link dies with it."""
    info = setup_info(token)
    if info is None:
        raise AuthError('This link has expired or was already used. Ask the office for a new one.', 404)
    password = _check_password(password)
    if info['username'] in password.lower():
        raise AuthError('Do not use your login name in the password.')
    n = db.execute("""UPDATE app_users SET password_hash = %s, setup_hash = NULL, setup_expires = NULL,
                        failed_count = 0, locked_until = NULL, last_login_at = now()
                      WHERE setup_hash = %s AND setup_expires > now() AND active""",
                   (generate_password_hash(password), _hash(token)))
    if not n:
        raise AuthError('This link has expired or was already used. Ask the office for a new one.', 404)
    end_all(info['id'])
    return info, start_session(info['id'])


# ---------------------------------------------------------------------------
# The owner's /users page
# ---------------------------------------------------------------------------

def list_users():
    rows = db.q("""SELECT u.*, e.name AS employee_name, e.designation,
                          (SELECT count(*) FROM app_sessions s WHERE s.user_id = u.id AND s.expires_at > now()) AS devices
                   FROM app_users u LEFT JOIN employees e ON e.id = u.employee_id
                   ORDER BY (u.role = 'staff'), u.active DESC, lower(u.name)""")
    now = _now()
    return [{**_public(r), 'active': r['active'], 'employeeName': r['employee_name'], 'designation': r['designation'],
             'ready': r['password_hash'] is not None,
             'linkOpen': bool(r['setup_hash'] and r['setup_expires'] and r['setup_expires'] > now),
             'devices': r['devices'],
             'lastLoginAt': r['last_login_at'].isoformat() if r['last_login_at'] else None} for r in rows]


def _get(user_id):
    row = db.q_one("SELECT * FROM app_users WHERE id = %s", (int(user_id),))
    if row is None:
        raise AuthError('That login no longer exists.', 404)
    return row


def create_user(role, username, name, employee_id=None, language='en'):
    """-> (user, one-time link token)"""
    username = str(username or '').strip().lower()
    if not _USERNAME.match(username):
        raise AuthError('The login name needs 3 to 30 letters or numbers, with no spaces.')
    if role not in ('owner', 'office', 'staff'):
        raise AuthError('Choose who this login is for.')
    if role == 'staff':
        emp = db.q_one("SELECT id, name FROM employees WHERE id = %s", (str(employee_id or ''),))
        if emp is None:
            raise AuthError('Choose the employee.')
        employee_id, name = emp['id'], (str(name or '').strip() or emp['name'].strip())
    else:
        employee_id, name = None, str(name or '').strip()
    if not name:
        raise AuthError('Type the name.')
    token = secrets.token_urlsafe(32)
    try:
        row = db.q_one("""INSERT INTO app_users (username, name, role, employee_id, language, setup_hash, setup_expires)
                          VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING *""",
                       (username, name[:120], role, employee_id, 'ar' if language == 'ar' else 'en',
                        _hash(token), _now() + timedelta(hours=SETUP_HOURS)))
    except IntegrityError as e:
        raise AuthError('That employee already has a login.' if 'employee' in str(e)
                        else 'That login name is already used.')
    return _public(row), token


def new_link(user_id):
    """Reset: the old password and every logged-in device stop now; a fresh one-time link is returned."""
    row = _get(user_id)
    if not row['active']:
        raise AuthError('Switch this login on first.')
    token = secrets.token_urlsafe(32)
    db.execute("""UPDATE app_users SET password_hash = NULL, setup_hash = %s, setup_expires = %s,
                    failed_count = 0, locked_until = NULL WHERE id = %s""",
               (_hash(token), _now() + timedelta(hours=SETUP_HOURS), row['id']))
    end_all(row['id'])
    return token


def set_active(user_id, active, by_user_id=None):
    row = _get(user_id)
    if not active and row['id'] == by_user_id:
        raise AuthError('You cannot switch off your own login.')
    db.execute("""UPDATE app_users SET active = %s,
                    setup_hash = CASE WHEN %s THEN setup_hash END WHERE id = %s""",
               (bool(active), bool(active), row['id']))
    if not active:
        end_all(row['id'])


def set_language(user_id, language):
    row = _get(user_id)
    db.execute("UPDATE app_users SET language = %s WHERE id = %s", ('ar' if language == 'ar' else 'en', row['id']))
    _forget(user_id=row['id'])
