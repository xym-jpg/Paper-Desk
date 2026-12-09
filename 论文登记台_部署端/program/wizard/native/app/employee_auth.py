"""Self-declared employee IDs and their browser sessions."""
import hashlib
import re
import secrets
import time

SESSION_SECONDS = 30 * 24 * 60 * 60
COOKIE_FLAGS = 'Path=/; HttpOnly; SameSite=Strict'


class SessionError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class LoginRequired(SessionError):
    def __init__(self):
        super().__init__(401, '请先用工号登录。')


def initialize(db):
    db.execute('CREATE TABLE IF NOT EXISTS employee_cookie_scope (id INTEGER PRIMARY KEY CHECK(id=1), suffix TEXT NOT NULL)')
    db.execute('INSERT OR IGNORE INTO employee_cookie_scope VALUES (1,?)', (secrets.token_hex(8),))
    db.execute("""CREATE TABLE IF NOT EXISTS employee_sessions (
        token_hash BLOB PRIMARY KEY, employee_id TEXT NOT NULL, expires_at INTEGER NOT NULL
    )""")
    db.execute('CREATE INDEX IF NOT EXISTS employee_session_expiry ON employee_sessions(expires_at)')


def cookie_name(db, role='site_employee'):
    suffix = db.execute('SELECT suffix FROM employee_cookie_scope WHERE id=1').fetchone()[0]
    return f'paperdesk_{role}_{suffix}'


def token_digest(token):
    return hashlib.sha256(token.encode('ascii')).digest()


def site_token_digest(token):
    # Pre-upgrade API-only sessions must be confirmed at the new entry page.
    return token_digest('site-employee:' + token)


def cookie_digest(headers, name, hash_token=token_digest):
    matches = []
    for header in headers.get_all('Cookie', []):
        for part in header.split(';'):
            key, _, value = part.strip().partition('=')
            if key == name:
                matches.append(value)
    if len(matches) == 1 and re.fullmatch(r'[a-f0-9]{64}', matches[0]):
        return hash_token(matches[0])
    return None


def session_digest(db, handler, role='site_employee'):
    hash_token = site_token_digest if role == 'site_employee' else token_digest
    return cookie_digest(handler.headers, cookie_name(db, role), hash_token)


def current(db, digest):
    if digest is None:
        return None
    row = db.execute('SELECT employee_id FROM employee_sessions WHERE token_hash=? AND expires_at>?',
                     (digest, int(time.time()))).fetchone()
    return row[0] if row else None


def require(db, digest):
    employee = current(db, digest)
    if employee is None:
        raise LoginRequired()
    return employee


def session_endpoint(handler, db):
    name = cookie_name(db)
    previous = cookie_digest(handler.headers, name, site_token_digest)
    if handler.command == 'GET':
        handler.send(200, {'employee_id': current(db, previous)})
        return
    if handler.command not in ('POST', 'DELETE'):
        raise SessionError(405, '操作不支持。')
    data = handler.read_json(limit=4096)
    employee = None
    token = ''
    if handler.command == 'POST':
        value = data.get('employee_id')
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', value.strip()):
            raise ValueError('工号须为 1 至 64 位，以字母或数字开头，可含点、下划线和短横线。')
        employee = value.strip().lower()
        token = secrets.token_hex(32)
    db.execute('BEGIN IMMEDIATE')
    now = int(time.time())
    # Older releases used a different cookie limited to /api. Revoke it on
    # confirmation or sign-out so a stale browser cannot retain the old role.
    legacy = session_digest(db, handler, 'employee')
    for digest in {previous, legacy} - {None}:
        db.execute('DELETE FROM category_sessions WHERE employee_token=?', (digest,))
        db.execute('DELETE FROM employee_sessions WHERE token_hash=?', (digest,))
    db.execute('DELETE FROM employee_sessions WHERE expires_at<=?', (now,))
    if employee:
        db.execute('INSERT INTO employee_sessions VALUES (?,?,?)', (site_token_digest(token), employee, now + SESSION_SECONDS))
    db.commit()
    cookie = f'{name}={token}; {COOKIE_FLAGS}'
    if employee is None:
        cookie += '; Max-Age=0'
    handler.send(200, {'employee_id': employee}, headers={'Set-Cookie': cookie})
