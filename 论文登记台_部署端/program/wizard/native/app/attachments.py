"""Paper research materials: HTTP links and downloadable local files."""
import re
import unicodedata
from urllib.parse import quote, unquote, urlsplit


MAX_BYTES = 20 * 1024 * 1024
EXTENSIONS = set('pdf doc docx xls xlsx ppt pptx txt md csv json png jpg jpeg webp zip 7z'.split())
METADATA = 'id,paper_id,kind,name,url,filename,size,created_at'
ROUTE = re.compile(r'/api/papers/([0-9]{1,19})/attachments(?:/([0-9]{1,19})(/download)?)?')


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS attachments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK(kind IN ('file','link')),
        name TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', filename TEXT NOT NULL DEFAULT '',
        size INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        content BLOB
    )""")
    db.execute('CREATE INDEX IF NOT EXISTS attachments_paper ON attachments(paper_id,id)')


def attachment_metadata(row):
    entry = dict(row)
    url = '/api/papers/{paper_id}/attachments/{id}/download'.format(**entry)
    entry['download_url'] = url if entry['kind'] == 'file' else ''
    return entry


def list_for(db, paper_id):
    rows = db.execute(f'SELECT {METADATA} FROM attachments WHERE paper_id=? ORDER BY id', (paper_id,))
    return [attachment_metadata(row) for row in rows]


def add_to_paper_list(db, papers):
    by_id = {paper['id']: paper for paper in papers}
    for paper in papers:
        paper['attachments'] = []
    for row in db.execute(f'SELECT {METADATA} FROM attachments ORDER BY paper_id,id'):
        by_id[row['paper_id']]['attachments'].append(attachment_metadata(row))


def parse_link(data):
    name, url = data.get('name'), data.get('url')
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise ValueError('请填写成果名称（最多 200 个字符）。')
    if not isinstance(url, str) or len(url.strip()) > 8192:
        raise ValueError('请输入完整的 HTTP 或 HTTPS 分享链接。')
    url = url.strip()
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme in ('http', 'https') and parsed.hostname
                 and (parsed.port is None or parsed.port > 0)
                 and not any(c.isspace() or ord(c) < 32 or c == '\\' for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('请输入完整的 HTTP 或 HTTPS 分享链接。')
    return name.strip(), url


def file_name(header):
    name = unquote(header or '', errors='strict')
    if (not name or len(name.encode('utf-8')) > 240 or name != name.strip()
            or name.startswith('.') or name.endswith('.') or any(c in '<>:"/\\|?*' for c in name)
            or any(unicodedata.category(c) in ('Cc', 'Cf') for c in name)
            or re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])', name.split('.')[0].rstrip(), re.I)):
        raise ValueError('文件名无效，请使用不含路径或特殊字符的文件名。')
    if '.' not in name or name.rsplit('.', 1)[-1].lower() not in EXTENSIONS:
        raise RequestError(415, '不支持该文件类型，请上传常用文档、图片或压缩包。')
    return name


def dispatch(handler, db, route):
    parent, attachment, download = route.groups()
    paper_id = int(parent)
    attachment_id = int(attachment) if attachment is not None else None
    if paper_id > 2**63-1 or (attachment_id is not None and attachment_id > 2**63-1):
        raise RequestError(404, '记录不存在。')
    method = handler.command
    if method == 'GET':
        if attachment_id is None:
            db.execute('BEGIN')
            if not db.execute('SELECT 1 FROM papers WHERE id=?', (paper_id,)).fetchone():
                raise RequestError(404, '论文不存在。')
            items = list_for(db, paper_id)
            db.commit()
            handler.send(200, {'attachments': items})
            return
        if download:
            row = db.execute("SELECT filename,content FROM attachments WHERE id=? AND paper_id=? AND kind='file'",
                             (attachment_id, paper_id)).fetchone()
            if row is None:
                raise RequestError(404, '文件不存在。')
            filename = row['filename']
            extension = filename.rsplit('.', 1)[-1].lower()
            disposition = "attachment; filename=\"download.{}\"; filename*=UTF-8''{}".format(
                extension, quote(filename, safe=''))
            handler.send(200, row['content'], 'application/octet-stream', {'Content-Disposition': disposition})
            return
    if method == 'POST' and attachment_id is None:
        handler.signature(db)
        content_type = handler.headers.get_content_type()
        if content_type == 'application/json':
            name, url = parse_link(handler.read_json())
            kind, filename, content = 'link', '', None
        elif content_type == 'application/octet-stream':
            filename = file_name(handler.headers.get('X-Filename'))
            content = handler.read_body(MAX_BYTES, allow_empty=True)
            name, url, kind = filename, '', 'file'
        else:
            raise RequestError(415, '请提交 JSON 链接或二进制文件。')
        # Read the upload before acquiring the database write lock.
        db.execute('BEGIN IMMEDIATE')
        actor = handler.signature(db)
        if not db.execute('SELECT 1 FROM papers WHERE id=?', (paper_id,)).fetchone():
            raise RequestError(404, '论文不存在。')
        result = db.execute('INSERT INTO attachments(paper_id,kind,name,url,filename,size,content) '
                            'VALUES (?,?,?,?,?,?,?)', (paper_id, kind, name, url, filename, len(content or b''), content))
        handler.record_change(db, paper_id, actor, 'attachment.add', result.lastrowid)
        row = db.execute(f'SELECT {METADATA} FROM attachments WHERE id=?', (result.lastrowid,)).fetchone()
        db.commit()
        handler.send(201, attachment_metadata(row))
        return
    if method == 'DELETE' and attachment_id is not None and not download:
        db.execute('BEGIN IMMEDIATE')
        actor = handler.signature(db)
        count = db.execute('DELETE FROM attachments WHERE paper_id=? AND id=?', (paper_id, attachment_id)).rowcount
        if not count:
            raise RequestError(404, '成果不存在或已删除。')
        handler.record_change(db, paper_id, actor, 'attachment.delete', attachment_id)
        db.commit()
        handler.send(200, {'ok': True})
        return
    raise RequestError(405, '操作不支持。')
