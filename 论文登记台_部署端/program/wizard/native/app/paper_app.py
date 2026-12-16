"""SQLite storage and paper API for the native service."""
import hashlib
import json
import re
import sqlite3
import unicodedata
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import quote, urlsplit

import attachments
import category_auth
import employee_auth
import excel_import
import paper_identity

BASE = Path(__file__).resolve().parent
DB = BASE / 'data' / 'papers.sqlite3'
FIELDS = 'direction module short_name title published reference url problem mechanism evidence reading importance notes owner'.split()
READING = ('未读', '在读', '已读')
PRIORITY = ('重要', '一般', '不重要')
LEGACY_PRIORITY = {'未分级': '一般', '重点': '重要'}


def connect():
    db = sqlite3.connect(DB, timeout=8)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def person_name(value):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= 80
            or any(unicodedata.category(c).startswith('C') or c in '\u2028\u2029' for c in value)):
        raise ValueError('请填写姓名或工号（1 至 80 个字符）。')
    return value.strip()


def category_name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('分类名称不能为空。')
    return value.strip()


def find_name(names, value):
    key = value.casefold()
    return next((name for name in names if name.casefold() == key), None)


def register_direction(catalog, value):
    name = category_name(value)
    existing = find_name(catalog['directions'], name)
    if existing is not None:
        return existing
    catalog['directions'].append(name)
    catalog['modules'][name] = []
    return name


def register_module(catalog, direction, value):
    name = category_name(value)
    names = catalog['modules'][direction]
    existing = find_name(names, name)
    if existing is not None:
        return existing
    names.append(name)
    return name


def load_catalog(db):
    rows = db.execute("SELECT name,value FROM metadata WHERE name IN ('directions','modules')")
    return {name: json.loads(value) for name, value in rows}


def save_catalog(db, catalog):
    for key, value in catalog.items():
        db.execute('INSERT OR REPLACE INTO metadata (name,value) VALUES (?,?)',
                   (key, json.dumps(value, ensure_ascii=False)))


def validate(data, *, creating=False, previous_url=None):
    if any(not isinstance(data.get(f, ''), str) for f in FIELDS):
        raise ValueError('请填写文本。')
    paper = {f: data.get(f, '').strip() for f in FIELDS}
    if creating:
        paper['title'] = paper['title'] or paper['short_name']
        required = {'title': '论文名称', 'url': '原文链接', 'direction': '调研方向', 'module': '调研模块'}
        missing = [label for field, label in required.items() if not paper[field]]
        if missing:
            raise ValueError('请填写' + '、'.join(missing) + '。')
    if not paper['direction'] or not (paper['title'] or paper['short_name']):
        raise ValueError('请填写方向和论文名称。')
    paper['reading'] = paper['reading'] or '未读'
    priority = paper['importance'] or '一般'
    paper['importance'] = LEGACY_PRIORITY.get(priority, priority)
    if paper['reading'] not in READING or paper['importance'] not in PRIORITY:
        raise ValueError('请选择有效的阅读状态和重要性。')
    validate_link = creating or (previous_url is not None and data.get('url') != previous_url)
    if paper['url'] and validate_link:
        try:
            address = paper['url']
            parsed = urlsplit(address)
            valid = (parsed.scheme in ('http', 'https') and parsed.hostname
                     and (parsed.port is None or parsed.port > 0)
                     and not any(c.isspace() or ord(c) < 32 or c == '\\' for c in address))
        except ValueError:
            valid = False
        if not valid:
            raise ValueError('请输入完整有效的 HTTP 或 HTTPS 链接。')
    return paper


IDENTITY_FIELDS = 'id,title,short_name,url,direction,module,owner'


def identity_rows(db):
    return db.execute('SELECT ' + IDENTITY_FIELDS + ' FROM papers ORDER BY id')


class DuplicatePaper(Exception):
    def __init__(self, matches):
        super().__init__('该调研模块已登记相同原文链接，请查看已有论文。')
        self.matches = matches


def matching_papers(db, key, excluded=None, previous=None):
    if key is None or (previous is not None and key == paper_identity.scoped_url_key(previous)):
        return []
    catalog = load_catalog(db)
    direction = find_name(catalog['directions'], key[0])
    module = find_name(catalog['modules'].get(direction, []), key[1])
    if module is None:
        return []
    rows = db.execute('SELECT ' + IDENTITY_FIELDS + ' FROM papers WHERE direction=? AND module=?',
                      (direction, module))
    return paper_identity.find_matches(rows, key, excluded)


def check_identity(db, paper, previous=None):
    excluded = previous['id'] if previous is not None else None
    matches = matching_papers(db, paper_identity.scoped_url_key(paper), excluded, previous)
    if matches:
        raise DuplicatePaper(matches)


def insert_paper(db, paper):
    marks = ','.join('?' for _ in FIELDS)
    return db.execute(f"INSERT INTO papers ({','.join(FIELDS)}) VALUES ({marks})",
                      [paper[f] for f in FIELDS]).lastrowid


def initialize():
    DB.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY,value TEXT NOT NULL)')
        columns = [name + ' TEXT NOT NULL' for name in FIELDS if name != 'owner']
        columns.append("owner TEXT NOT NULL DEFAULT ''")
        db.execute('CREATE TABLE IF NOT EXISTS papers (id INTEGER PRIMARY KEY AUTOINCREMENT,'
                   'version INTEGER NOT NULL DEFAULT 1,' + ','.join(columns) + ')')
        existing_columns = {row['name'] for row in db.execute('PRAGMA table_info(papers)')}
        for name in ('owner', 'last_editor'):
            if name not in existing_columns:
                db.execute(f"ALTER TABLE papers ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        # Preserve the operation signature even when the related paper or attachment is removed.
        db.execute("""CREATE TABLE IF NOT EXISTS paper_changes (
            id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL, attachment_id INTEGER,
            action TEXT NOT NULL, actor TEXT NOT NULL, changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS paper_tags (
            paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            direction TEXT NOT NULL, module TEXT NOT NULL,
            PRIMARY KEY (paper_id, direction, module)
        )""")
        attachments.initialize(db)
        employee_auth.initialize(db)
        category_auth.initialize(db)
        current = load_catalog(db)
        if 'directions' not in current:
            current = {'directions': [], 'modules': {}}
        for old, new in LEGACY_PRIORITY.items():
            db.execute('UPDATE papers SET importance=? WHERE importance=?', (new, old))
        catalog = {'directions': [], 'modules': {}}
        for name in current['directions']:
            register_direction(catalog, name)
        for name, modules in current['modules'].items():
            direction = register_direction(catalog, name)
            for module in modules:
                register_module(catalog, direction, module)
        # Include free-text categories entered in earlier app versions.
        pairs = db.execute('SELECT DISTINCT direction,module FROM papers').fetchall()
        for name, module in pairs:
            direction = register_direction(catalog, name)
            canonical_module = register_module(catalog, direction, module) if module.strip() else ''
            if direction != name or canonical_module != module:
                db.execute('UPDATE papers SET direction=?,module=? WHERE direction=? AND module=?',
                           (direction, canonical_module, name, module))
        save_catalog(db, catalog)


def paper_classification(db, paper, catalog=None):
    if catalog is None:
        catalog = load_catalog(db)
    direction = find_name(catalog['directions'], paper['direction'])
    if direction is None:
        raise ValueError('请先新增该方向。')
    paper['direction'] = direction
    if paper['module']:
        canonical = find_name(catalog['modules'][direction], paper['module'])
        if canonical is None:
            raise ValueError('请选择该方向下已登记的调研模块。')
        paper['module'] = canonical


def read_paper_tags(db, paper_id=None):
    sql = 'SELECT paper_id,direction,module FROM paper_tags'
    where, args = ('', ()) if paper_id is None else (' WHERE paper_id=?', (paper_id,))
    tags = {}
    for ident, direction, module in db.execute(sql + where + ' ORDER BY direction,module', args):
        tags.setdefault(ident, []).append({'direction': direction, 'module': module})
    return tags


def save_paper_tags(db, ident, paper, data):
    primary = (paper['direction'], paper['module'])
    if 'tags' not in data:
        # Older clients can edit a paper without resending its tags.
        db.execute('DELETE FROM paper_tags WHERE paper_id=? AND direction=? AND module=?', (ident, *primary))
        return
    tags = data['tags']
    if not isinstance(tags, list):
        raise ValueError('请选择有效的专题标签。')
    catalog = load_catalog(db)
    selected = set()
    for tag in tags:
        if not isinstance(tag, dict):
            raise ValueError('请选择有效的专题标签。')
        direction = find_name(catalog['directions'], category_name(tag.get('direction')))
        module = find_name(catalog['modules'].get(direction, ()), category_name(tag.get('module')))
        if direction is None or module is None:
            raise ValueError('专题标签中的方向或子模块不存在。')
        if (direction, module) != primary:
            selected.add((direction, module))
    db.execute('DELETE FROM paper_tags WHERE paper_id=?', (ident,))
    db.executemany('INSERT INTO paper_tags (paper_id,direction,module) VALUES (?,?,?)',
                   ((ident, direction, module) for direction, module in sorted(selected)))


def prepare_import(db, records, actor):
    catalog = load_catalog(db)
    topics = {}
    for direction in catalog['directions']:
        for module in catalog['modules'][direction]:
            label = f'{direction}-{module}'.casefold()
            # A hyphen inside a name can make two distinct pairs look the same.
            topics[label] = None if label in topics else {'direction': direction, 'module': module}
    existing = {paper_identity.scoped_url_key(p) for p in identity_rows(db)}
    first_row = {}
    ready, rows = [], []
    for number, data, error in records:
        summary = {'row': number, 'title': data.get('title', ''), 'direction': data.get('direction', ''),
                   'module': data.get('module', ''), 'owner': data.get('owner') or actor,
                   'url': data.get('url', '')}
        rows.append(summary)
        try:
            if error:
                raise ValueError(error)
            missing = [name for name, field in excel_import.REQUIRED.items() if not data.get(field)]
            if missing:
                raise ValueError('请填写' + '、'.join(missing) + '。')
            if data.get('reading') and data['reading'] not in READING:
                raise ValueError('阅读状态应为未读、在读或已读。')
            if data.get('importance') and data['importance'] not in PRIORITY:
                raise ValueError('重要性应为重要、一般或不重要。')
            paper = validate(dict(data, owner=person_name(summary['owner'])), creating=True)
            paper_classification(db, paper, catalog)
            tags = []
            for label in re.split(r'[、;；\n]', data.get('tags', '')):
                if not label.strip():
                    continue
                topic = topics.get(label.strip().casefold())
                if topic is None:
                    raise ValueError(f'专题标签“{label.strip()}”不存在或有歧义，请核对分类对照表。')
                tags.append(topic)
        except ValueError as exc:
            summary.update(status='invalid', message=str(exc))
            continue
        key = paper_identity.scoped_url_key(paper)
        if key in existing:
            summary.update(status='duplicate', message='该方向和模块已登记相同原文。')
        elif key in first_row:
            summary.update(status='duplicate', message=f'与表内第 {first_row[key]} 行重复。')
        else:
            first_row[key] = number
            ready.append((paper, tags))
            summary.update(status='ready', message='可导入')
    return rows, ready


class CatalogError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def change_category(db, path, data, *, deleting):
    catalog = load_catalog(db)
    name = category_name(data.get('name'))
    if path == '/api/directions':
        names = catalog['directions']
        label = '方向'
    else:
        direction = find_name(catalog['directions'], category_name(data.get('direction')))
        if direction is None:
            raise CatalogError(404, '方向不存在。')
        names = catalog['modules'][direction]
        label = '模块'
    canonical = find_name(names, name)
    if deleting:
        if canonical is None:
            raise CatalogError(404, label + '不存在。')
        if path == '/api/directions':
            used = db.execute('SELECT 1 FROM papers WHERE direction=? '
                              'UNION ALL SELECT 1 FROM paper_tags WHERE direction=? LIMIT 1',
                              (canonical, canonical))
        else:
            used = db.execute('SELECT 1 FROM papers WHERE direction=? AND module=? '
                              'UNION ALL SELECT 1 FROM paper_tags WHERE direction=? AND module=? LIMIT 1',
                              (direction, canonical, direction, canonical))
        if used.fetchone():
            raise CatalogError(409, '该' + label + '下还有论文，请先调整相关论文的分类或专题标签。')
        names.remove(canonical)
        if path == '/api/directions':
            del catalog['modules'][canonical]
    else:
        if canonical is not None:
            raise CatalogError(409, '同名' + label + '已存在。')
        names.append(name)
        if path == '/api/directions':
            catalog['modules'][name] = []
    save_catalog(db, catalog)
    return catalog


class Handler(BaseHTTPRequestHandler):
    server_version = 'PaperDesk'

    def log_message(self, *args):
        pass

    def signature(self, db):
        actor = employee_auth.require(db, employee_auth.session_digest(db, self))
        expected = self.headers.get_all('X-Paperdesk-Employee', [])
        if expected and expected != [actor]:
            raise employee_auth.SessionError(409, '当前工号已切换，请确认工号后重新提交。')
        return actor

    @staticmethod
    def record_change(db, paper_id, actor, action, attachment_id=None):
        db.execute('INSERT INTO paper_changes(paper_id,attachment_id,actor,action) VALUES (?,?,?,?)',
                   (paper_id, attachment_id, actor, action))
        if action != 'paper.delete':
            db.execute("UPDATE papers SET last_editor=?, owner=CASE WHEN trim(owner)='' THEN ? ELSE owner END WHERE id=?",
                       (actor, actor, paper_id))

    def read_body(self, limit, *, allow_empty=False):
        size_text = self.headers.get('Content-Length', '')
        if self.headers.get('Transfer-Encoding') or not size_text.isascii() or not size_text.isdecimal():
            raise attachments.RequestError(400, '提交内容长度无效。')
        size = int(size_text)
        if size > limit:
            raise attachments.RequestError(413, '提交内容过大。')
        if not size and not allow_empty:
            raise ValueError('提交内容不能为空。')
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError('未收到完整内容。')
        return body

    def read_json(self, *, limit=300000):
        if self.headers.get_content_type() != 'application/json':
            raise attachments.RequestError(415, '需要 JSON 数据。')
        payload = json.loads(self.read_body(limit))
        if not isinstance(payload, dict):
            raise ValueError('请求格式不正确。')
        return payload

    def send(self, status, payload, mime='application/json; charset=utf-8', headers=None):
        data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Frame-Options', 'DENY')
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def serve_static(self, name, mime):
        self.send(200, (BASE / 'static' / name).read_bytes(), mime + '; charset=utf-8')

    def dispatch(self):
        try:
            path = urlsplit(self.path).path
            login_assets = {'/login.html': 'text/html', '/login.js': 'text/javascript', '/login.css': 'text/css'}
            if self.command == 'GET' and path in login_assets:
                self.serve_static(path[1:], login_assets[path])
                return
            with closing(connect()) as db, db:
                if path == '/api/employee-session':
                    employee_auth.session_endpoint(self, db)
                    return
                digest = employee_auth.session_digest(db, self)
                if self.command == 'GET' and path in ('/', '/index.html'):
                    name = 'index.html' if employee_auth.current(db, digest) else 'login.html'
                    self.serve_static(name, 'text/html')
                    return
                employee_auth.require(db, digest)
                self.dispatch_registry(db, path)
        except DuplicatePaper as error:
            self.send(409, {'code': 'duplicate_paper', 'error': str(error), 'matches': error.matches})
        except employee_auth.LoginRequired as error:
            self.send(error.status, {'code': 'employee_login_required', 'error': str(error)})
        except (CatalogError, attachments.RequestError, category_auth.AuthError, employee_auth.SessionError) as error:
            self.send(error.status, {'error': str(error)})
        except (ValueError, UnicodeError) as error:
            self.send(400, {'error': str(error)})
        except sqlite3.Error:
            self.send(503, {'error': '数据库暂时无法写入。'})

    def create_record(self, db, paper, data, actor):
        ident = insert_paper(db, paper)
        save_paper_tags(db, ident, paper, data)
        self.record_change(db, ident, actor, 'paper.create')
        return ident

    def import_papers(self, db, *, commit):
        self.signature(db)
        if self.headers.get_content_type() != excel_import.MIME:
            raise attachments.RequestError(415, '请上传 .xlsx 文件。')
        content = self.read_body(excel_import.MAX_BYTES)
        records = excel_import.read(content)
        # Parse outside the write lock. Recheck identity, classifications and duplicates
        # in the same transaction that writes the accepted rows.
        db.execute('BEGIN IMMEDIATE' if commit else 'BEGIN')
        actor = self.signature(db)
        rows, ready = prepare_import(db, records, actor)
        digest = hashlib.sha256(content)
        digest.update(json.dumps([actor, rows, ready], ensure_ascii=False, sort_keys=True).encode())
        preview = digest.hexdigest()
        if not commit:
            db.commit()
            self.send(200, {'preview': preview, 'rows': rows, 'ready': len(ready)})
            return
        if self.headers.get('X-Paperdesk-Preview') != preview:
            raise attachments.RequestError(409, '文件或登记数据已变化，请重新选择文件并核对预览。')
        if not ready:
            raise ValueError('没有可导入的新论文。')
        for paper, tags in ready:
            self.create_record(db, paper, {'tags': tags}, actor)
        db.commit()
        self.send(201, {'imported': len(ready), 'skipped': len(rows) - len(ready)})

    def dispatch_registry(self, db, path):
        static_files = {'/style.css': 'text/css', '/app.js': 'text/javascript',
                        '/attachments.js': 'text/javascript', '/attachments.css': 'text/css'}
        if self.command == 'GET' and path in static_files:
            self.serve_static(path[1:], static_files[path])
            return
        if path == '/api/papers/import-template' and self.command == 'GET':
            filename = quote('论文批量导入模板.xlsx')
            self.send(200, excel_import.template(load_catalog(db)), excel_import.MIME,
                      {'Content-Disposition': f"attachment; filename*=UTF-8''{filename}"})
            return
        if path in ('/api/papers/import-preview', '/api/papers/import'):
            if self.command != 'POST':
                self.send(405, {'error': '操作不支持。'})
                return
            self.import_papers(db, commit=path.endswith('/import'))
            return
        if path == '/api/category-session':
            category_auth.session_endpoint(self, db)
            return
        attachment_route = attachments.ROUTE.fullmatch(path)
        if attachment_route:
            attachments.dispatch(self, db, attachment_route)
            return
        if path in ('/api/papers/duplicate-check', '/api/papers/duplicates'):
            checking = path.endswith('/duplicate-check')
            if self.command != ('POST' if checking else 'GET'):
                self.send(405, {'error': '操作不支持。'})
                return
            query = paper_identity.preview_key(self.read_json()) if checking else None
            db.execute('BEGIN')
            if checking:
                key, excluded = query
                previous = None
                if excluded is not None:
                    previous = db.execute('SELECT ' + IDENTITY_FIELDS + ' FROM papers WHERE id=?',
                                          (excluded,)).fetchone()
                payload = {'matches': matching_papers(db, key, excluded, previous)}
            else:
                payload = {'groups': paper_identity.duplicate_groups(identity_rows(db))}
            db.commit()
            self.send(200, payload)
            return
        is_taxonomy = path in ('/api/directions', '/api/modules')
        if path == '/api/papers' or is_taxonomy:
            ident = None
        elif path.startswith('/api/papers/') and path.split('/')[-1].isdecimal() and path.count('/') == 3:
            ident = int(path.split('/')[-1])
        else:
            self.send(404, {'error': '页面不存在。'})
            return
        if ident is not None and ident > 9223372036854775807:
            self.send(404, {'error': '记录不存在。'})
            return
        if is_taxonomy and self.command not in ('POST', 'DELETE'):
            self.send(405, {'error': '操作不支持。'})
            return
        if self.command == 'GET':
            db.execute('BEGIN')
            if ident is None:
                result = load_catalog(db)
                result['papers'] = [dict(row) for row in db.execute('SELECT * FROM papers ORDER BY id')]
                tags = read_paper_tags(db)
                for paper in result['papers']:
                    paper['tags'] = tags.get(paper['id'], [])
                attachments.add_to_paper_list(db, result['papers'])
                db.commit()
                self.send(200, result)
            else:
                row = db.execute('SELECT * FROM papers WHERE id=?', (ident,)).fetchone()
                paper = dict(row) if row else None
                if paper is not None:
                    paper['attachments'] = attachments.list_for(db, ident)
                    paper['tags'] = read_paper_tags(db, ident).get(ident, [])
                db.commit()
                if paper is None:
                    self.send(404, {'error': '记录不存在。'})
                else:
                    self.send(200, paper)
            return
        if is_taxonomy:
            digest = employee_auth.session_digest(db, self, 'category')
            employee_token = employee_auth.session_digest(db, self)
            category_auth.require_admin(db, digest, employee_token)
        else:
            self.signature(db)
        data = self.read_json()
        db.execute('BEGIN IMMEDIATE')
        if is_taxonomy:
            # Check again under the same lock as the change: a local revocation wins
            # even if it completed while this client was sending its request body.
            category_auth.require_admin(db, digest, employee_token)
            deleting = self.command == 'DELETE'
            catalog = change_category(db, path, data, deleting=deleting)
            db.commit()
            self.send(200 if deleting else 201, catalog)
            return
        actor = self.signature(db)
        if ident is None and self.command == 'POST':
            data['owner'] = person_name(data['new_owner']) if 'new_owner' in data else actor
            paper = validate(data, creating=True)
            paper_classification(db, paper)
            check_identity(db, paper)
            ident = self.create_record(db, paper, data, actor)
            created = dict(db.execute('SELECT * FROM papers WHERE id=?', (ident,)).fetchone())
            created['attachments'] = []
            created['tags'] = read_paper_tags(db, ident).get(ident, [])
            db.commit()
            self.send(201, created)
            return
        if ident is not None and self.command in ('PUT', 'DELETE'):
            if type(data.get('version')) is not int:
                raise ValueError('缺少记录版本。')
            current = db.execute('SELECT version,' + IDENTITY_FIELDS + ' FROM papers WHERE id=?', (ident,)).fetchone()
            if current is None or current['version'] != data['version']:
                self.send(409, {'error': '记录已更新或删除，请刷新后再操作。'})
                return
            if self.command == 'DELETE':
                self.record_change(db, ident, actor, 'paper.delete')
                db.execute('DELETE FROM papers WHERE id=?', (ident,))
                saved = {'ok': True}
            else:
                data['owner'] = person_name(data['new_owner']) if 'new_owner' in data else current['owner'] or actor
                paper = validate(data, previous_url=current['url'])
                paper_classification(db, paper)
                check_identity(db, paper, current)
                db.execute('UPDATE papers SET ' + ','.join(f + '=?' for f in FIELDS)
                           + ',version=version+1 WHERE id=?', [paper[f] for f in FIELDS] + [ident])
                save_paper_tags(db, ident, paper, data)
                self.record_change(db, ident, actor, 'paper.edit')
                saved = dict(db.execute('SELECT * FROM papers WHERE id=?', (ident,)).fetchone())
                saved['attachments'] = attachments.list_for(db, ident)
                saved['tags'] = read_paper_tags(db, ident).get(ident, [])
            db.commit()
            self.send(200, saved)
            return
        self.send(405, {'error': '操作不支持。'})

    do_GET = do_POST = do_PUT = do_DELETE = dispatch
