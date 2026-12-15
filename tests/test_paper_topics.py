"""Exercise the public paper API against an isolated, temporary registry."""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

APP = Path(__file__).resolve().parents[1] / '论文登记台_部署端/program/wizard/native/app'
sys.path.insert(0, str(APP))
import excel_backup
import native_site
import paper_app


PRIMARY = {'direction': '长序列', 'module': '调度'}
EXTRA = {'direction': 'Agent-推理', 'module': 'KV-缓存'}
SAME_DIRECTION = {'direction': '长序列', 'module': '上下文并行'}
PAPER = dict(PRIMARY, title='示例论文', url='https://example.org/paper')


class PaperTopicsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db_path = patch.object(paper_app, 'DB', Path(temp.name) / 'fixture.sqlite3')
        db_path.start()
        self.addCleanup(db_path.stop)
        paper_app.initialize()
        with closing(paper_app.connect()) as db, db:
            paper_app.save_catalog(db, {
                'directions': ['长序列', 'Agent-推理'],
                'modules': {'长序列': ['调度', '上下文并行'], 'Agent-推理': ['KV-缓存', '调度']},
            })

        self.server = native_site.SiteServer(('127.0.0.1', 0), set())
        self.server.hosts.add(f'127.0.0.1:{self.server.server_port}')
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.cookie = ''
        self.request('POST', '/api/employee-session', {'employee_id': 'tester'})

    def request(self, method, path, payload=None, expected=200):
        host, port = self.server.server_address
        headers = {'Origin': f'http://{host}:{port}', 'Content-Type': 'application/json',
                   'Cookie': self.cookie}
        body = None if payload is None else json.dumps(payload).encode()
        with closing(HTTPConnection(host, port, timeout=5)) as conn:
            conn.request(method, path, body, headers)
            response = conn.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            if response.getheader('Set-Cookie'):
                self.cookie = response.getheader('Set-Cookie').split(';')[0]
            return result

    def create(self, **overrides):
        return self.request('POST', '/api/papers', dict(PAPER, **overrides), 201)

    def test_multiple_topics_share_one_record(self):
        alias = {'direction': ' agent-推理 ', 'module': 'kv-缓存'}
        paper = self.create(tags=[PRIMARY, EXTRA, SAME_DIRECTION, alias], new_owner='甲、乙')
        self.assertEqual(paper['tags'], [EXTRA, SAME_DIRECTION])
        self.assertEqual(paper['last_editor'], 'tester')
        self.assertEqual(paper['owner'], '甲、乙')
        self.assertEqual(self.request('GET', '/api/papers')['papers'], [paper])
        path = f"/api/papers/{paper['id']}"
        edited = self.request('PUT', path, dict(paper, new_owner='丙', tags=[EXTRA]))
        self.assertEqual(edited['owner'], '丙')
        self.assertEqual(edited['tags'], [EXTRA])
        self.assertEqual(self.request('GET', path), edited)
        cleared = self.request('PUT', path, dict(edited, tags=[]))
        self.assertEqual(cleared['tags'], [])
        self.assertEqual(cleared['direction'], PRIMARY['direction'])

    def test_legacy_edit_and_change_of_primary_topic(self):
        paper = self.create(tags=[EXTRA, SAME_DIRECTION])
        self.assertEqual(paper['owner'], 'tester')
        path = f"/api/papers/{paper['id']}"
        tags = paper.pop('tags')
        edited = self.request('PUT', path, dict(paper, reading='已读'))
        self.assertEqual(edited['tags'], tags)
        edited.pop('tags')
        moved = self.request('PUT', path, dict(edited, **EXTRA))
        self.assertEqual(moved['tags'], [SAME_DIRECTION])

    def test_invalid_tag_and_stale_version_do_not_partially_update_paper(self):
        paper = self.create(tags=[EXTRA])
        path = f"/api/papers/{paper['id']}"
        for tags in ('invalid', [None], [dict(EXTRA, module='上下文并行')]):
            with self.subTest(tags=tags):
                self.request('PUT', path, dict(paper, tags=tags, new_owner='乙'), 400)
                self.assertEqual(self.request('GET', path), paper)
        self.request('PUT', path, dict(paper, tags=[], version=0), 409)
        self.assertEqual(self.request('GET', path), paper)

    def test_catalog_protection_and_cascade(self):
        paper = self.create(tags=[EXTRA])
        targets = [('/api/directions', {'name': EXTRA['direction']}),
                   ('/api/modules', {'direction': EXTRA['direction'], 'name': EXTRA['module']})]
        with closing(paper_app.connect()) as db:
            for path, target in targets:
                with self.assertRaises(paper_app.CatalogError) as caught:
                    paper_app.change_category(db, path, target, deleting=True)
                self.assertEqual(caught.exception.status, 409)
        self.request('DELETE', f"/api/papers/{paper['id']}", {'version': paper['version']})
        with closing(paper_app.connect()) as db:
            self.assertEqual(paper_app.read_paper_tags(db), {})

    def test_upgrade_and_excel_export_with_and_without_tags_table(self):
        paper = self.create()
        with closing(paper_app.connect()) as db, db:
            db.execute('DROP TABLE paper_tags')
        old = excel_backup.backup_for_day(paper_app.DB, directory=paper_app.DB.parent / 'old')
        self.assertTrue(old.is_file())
        paper_app.initialize()
        paper_app.initialize()
        path = f"/api/papers/{paper['id']}"
        self.assertEqual(self.request('GET', path), paper)
        self.request('PUT', path, dict(paper, tags=[EXTRA]))
        saved = excel_backup.backup_for_day(paper_app.DB, directory=paper_app.DB.parent / 'new')
        with ZipFile(saved) as book:
            sheet = ElementTree.fromstring(book.read('xl/worksheets/sheet1.xml'))
        rows = sheet.findall('.//{*}row')
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].findall('{*}c')[-1].findtext('.//{*}t'), '其他专题标签')
        self.assertEqual(rows[1].findall('{*}c')[-1].findtext('.//{*}t'), 'Agent-推理-KV-缓存')
