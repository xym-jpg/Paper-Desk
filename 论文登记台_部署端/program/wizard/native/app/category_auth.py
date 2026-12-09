"""Local category-administrator accounts and browser sessions (Python standard library)."""
import hashlib
import hmac
import secrets
import threading
import time
import unicodedata

import employee_auth


ROUNDS = 600_000
SESSION_SECONDS = 8 * 60 * 60
COOKIE_FLAGS = 'Path=/api; HttpOnly; SameSite=Strict'
DUMMY_SALT = secrets.token_bytes(16)
DUMMY_VERIFIER = bytes(32)


class AuthError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS category_admins (
        username_key TEXT PRIMARY KEY, display_name TEXT NOT NULL,
        salt BLOB NOT NULL, rounds INTEGER NOT NULL, verifier BLOB NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS category_sessions (
        token_hash BLOB PRIMARY KEY, username_key TEXT NOT NULL
        REFERENCES category_admins(username_key) ON DELETE CASCADE, expires_at INTEGER NOT NULL
    )""")
    if 'employee_token' not in {row[1] for row in db.execute('PRAGMA table_info(category_sessions)')}:
        db.execute('ALTER TABLE category_sessions ADD COLUMN employee_token BLOB')
        db.execute('DELETE FROM category_sessions')
    db.execute('CREATE INDEX IF NOT EXISTS category_sessions_employee ON category_sessions(employee_token)')
    db.execute('CREATE INDEX IF NOT EXISTS category_sessions_user ON category_sessions(username_key)')
    db.execute('CREATE INDEX IF NOT EXISTS category_sessions_expiry ON category_sessions(expires_at)')


def username_parts(value):
    if not isinstance(value, str):
        raise ValueError('请输入管理员账号。')
    display = value.strip()
    if not 1 <= len(display) <= 80 or any(unicodedata.category(c).startswith('C') for c in display):
        raise ValueError('账号须为 1 至 80 个字符且不含控制字符。')
    return display.casefold(), display


def derive(password, salt, rounds):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, rounds)


def set_admin(db, username, password):
    key, display = username_parts(username)
    if not isinstance(password, str) or not 8 <= len(password) <= 256:
        raise ValueError('密码长度须为 8 至 256 个字符。')
    salt = secrets.token_bytes(16)
    verifier = derive(password, salt, ROUNDS)
    db.execute("""INSERT INTO category_admins (username_key,display_name,salt,rounds,verifier)
               VALUES (?,?,?,?,?) ON CONFLICT(username_key) DO UPDATE SET
               salt=excluded.salt, rounds=excluded.rounds, verifier=excluded.verifier""",
               (key, display, salt, ROUNDS, verifier))
    db.execute('DELETE FROM category_sessions WHERE username_key=?', (key,))
    return db.execute('SELECT display_name FROM category_admins WHERE username_key=?', (key,)).fetchone()[0]


def remove_admin(db, username):
    key, _ = username_parts(username)
    removed = db.execute('DELETE FROM category_admins WHERE username_key=?', (key,)).rowcount
    db.execute('DELETE FROM category_sessions WHERE username_key=?', (key,))
    return bool(removed)


def list_admins(db):
    return [row[0] for row in db.execute('SELECT display_name FROM category_admins ORDER BY username_key')]


def token_digest(token):
    return hashlib.sha256(token.encode('ascii')).digest()


def current_user(db, digest, employee_token):
    if digest is None or employee_token is None:
        return None
    row = db.execute("""SELECT a.display_name FROM category_sessions s JOIN category_admins a
                      ON a.username_key=s.username_key JOIN employee_sessions e ON e.token_hash=s.employee_token
                      WHERE s.token_hash=? AND e.token_hash=? AND min(s.expires_at, e.expires_at)>?""",
                     (digest, employee_token, int(time.time()))).fetchone()
    return row[0] if row else None


def require_admin(db, digest, employee_token):
    if current_user(db, digest, employee_token) is None:
        raise AuthError(403, '请使用获授权的分类管理员账号登录。')


class LoginLimit:
    """Bound expensive verifications per peer, across peers, and in flight."""
    def __init__(self):
        self.lock = threading.Lock()
        self.attempts = []
        self.active = 0

    def reserve(self, peer):
        now = time.monotonic()
        with self.lock:
            self.attempts = [entry for entry in self.attempts if entry[0] > now - 60]
            if (self.active >= 2 or len(self.attempts) >= 24
                    or sum(entry[1] == peer for entry in self.attempts) >= 5):
                raise AuthError(429, '登录尝试过于频繁，请稍后再试。')
            ticket = (now, peer, object())
            self.attempts.append(ticket)
            self.active += 1
            return ticket

    def finish(self, ticket, success):
        with self.lock:
            self.active -= 1
            if success and ticket in self.attempts:
                self.attempts.remove(ticket)


LOGIN_LIMIT = LoginLimit()


def login(db, data, peer, old_token, employee_token):
    employee_auth.require(db, employee_token)
    rejected = '账号或密码错误。'
    ticket = LOGIN_LIMIT.reserve(peer)
    success = False
    try:
        try:
            key, _ = username_parts(data.get('username'))
        except ValueError:
            raise AuthError(401, rejected) from None
        password = data.get('password')
        if not isinstance(password, str) or not 8 <= len(password) <= 256:
            raise AuthError(401, rejected)
        row = db.execute('SELECT display_name,salt,rounds,verifier FROM category_admins WHERE username_key=?',
                         (key,)).fetchone()
        display, salt, rounds, verifier = row if row else ('', DUMMY_SALT, ROUNDS, DUMMY_VERIFIER)
        if not hmac.compare_digest(derive(password, salt, rounds), verifier) or row is None:
            raise AuthError(401, rejected)
        # Perform the expensive hash outside the write transaction. Recheck after acquiring
        # the lock in case a local administrator revoked access or changed the password.
        db.execute('BEGIN IMMEDIATE')
        employee_auth.require(db, employee_token)
        valid = db.execute('SELECT 1 FROM category_admins WHERE username_key=? AND salt=? AND verifier=?',
                           (key, salt, verifier)).fetchone()
        if valid is None:
            raise AuthError(401, rejected)
        now = int(time.time())
        db.execute('DELETE FROM category_sessions WHERE expires_at<=?', (now,))
        if old_token is not None:
            db.execute('DELETE FROM category_sessions WHERE token_hash=?', (old_token,))
        token = secrets.token_hex(32)
        db.execute('INSERT INTO category_sessions(token_hash,username_key,expires_at,employee_token) VALUES (?,?,?,?)',
                   (token_digest(token), key, now + SESSION_SECONDS, employee_token))
        db.commit()
        success = True
        return display, token
    finally:
        LOGIN_LIMIT.finish(ticket, success)


def session_endpoint(handler, db):
    name = employee_auth.cookie_name(db, 'category')
    digest = employee_auth.cookie_digest(handler.headers, name)
    employee_token = employee_auth.session_digest(db, handler)
    if handler.command == 'GET':
        handler.send(200, {'user': current_user(db, digest, employee_token)})
        return
    if handler.command == 'POST':
        data = handler.read_json(limit=8192)
        user, token = login(db, data, handler.client_address[0], digest, employee_token)
        cookie = f'{name}={token}; Max-Age={SESSION_SECONDS}; {COOKIE_FLAGS}'
        handler.send(200, {'user': user}, headers={'Set-Cookie': cookie})
        return
    if handler.command == 'DELETE':
        handler.read_json(limit=8192)
        if digest is not None:
            db.execute('DELETE FROM category_sessions WHERE token_hash=?', (digest,))
            db.commit()
        cookie = f'{name}=; Max-Age=0; {COOKIE_FLAGS}'
        handler.send(200, {'user': None}, headers={'Set-Cookie': cookie})
        return
    raise AuthError(405, '操作不支持。')
