"""Merge the packaged paper-only Windows snapshot into an initialized native site."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import sys

# The installer uses isolated mode and both programs ship in the same read-only directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import paper_app
import paper_identity


SOURCE_DIGEST = '6f5bce1ee49a9d5768a4cdd74f44d878ca4db0d6e02035adf536de560e934aff'
RECEIPT_KEY = 'import.previous_windows_papers.v1'
ATTACHMENT_FIELDS = ('kind', 'name', 'url', 'filename', 'size', 'created_at', 'content')


def update_catalog(site, previous):
    live = paper_app.load_catalog(site)
    source = paper_app.load_catalog(previous)
    for name in source['directions']:
        direction = paper_app.register_direction(live, name)
        for module in source['modules'].get(name, ()):
            paper_app.register_module(live, direction, module)
    return live


def insert_new(site, row, catalog, preserve_id):
    data = {name:row[name] for name in paper_app.FIELDS}
    direction = paper_app.register_direction(catalog, data['direction'])
    data['direction'] = direction
    if data['module']:
        data['module'] = paper_app.register_module(catalog, direction, data['module'])
    data['version'] = row['version']
    if preserve_id:
        data['id'] = row['id']
    columns = ','.join(data)
    marks = ','.join('?' for _ in data)
    return site.execute('INSERT INTO papers ('+columns+') VALUES ('+marks+')',tuple(data.values())).lastrowid


def merge_papers(site, previous, catalog):
    by_key = {}
    for record in site.execute('SELECT id,direction,module,url FROM papers ORDER BY id'):
        key = paper_identity.scoped_url_key(record)
        if key is not None:
            by_key.setdefault(key, record['id'])
    # Preserve source IDs only on a pristine site, so historic links keep working without
    # attributing an unrelated local record's audit events to newly imported papers.
    sequence = site.execute("SELECT seq FROM sqlite_sequence WHERE name='papers'").fetchone()
    pristine = not (sequence and sequence[0]) and not site.execute('SELECT 1 FROM papers LIMIT 1').fetchone()
    if pristine:
        pristine = not site.execute('SELECT 1 FROM paper_changes LIMIT 1').fetchone()
    paper_map = {}
    added = 0
    for row in previous.execute('SELECT id,version,'+','.join(paper_app.FIELDS)+' FROM papers ORDER BY id'):
        key = paper_identity.scoped_url_key(row)
        # Keep all source rows and their original IDs on a new site. On an existing site
        # match a historical paper only against the same link in the same module.
        existing = None if pristine or key is None else by_key.get(key)
        if existing is None:
            existing = insert_new(site, row, catalog, pristine)
            added += 1
            if key is not None:
                by_key.setdefault(key, existing)
        paper_map[row['id']] = existing
    paper_app.save_catalog(site, catalog)
    return paper_map, added


def merge_attachments(site, previous, paper_map):
    added = 0
    fields = ','.join(ATTACHMENT_FIELDS)
    for row in previous.execute('SELECT paper_id,'+fields+' FROM attachments ORDER BY id'):
        target = paper_map[row['paper_id']]
        if row['kind']=='link':
            exists = site.execute("SELECT 1 FROM attachments WHERE paper_id=? AND kind='link' AND url=?",
                                  (target, row['url'])).fetchone()
        else:
            exists = site.execute("SELECT 1 FROM attachments WHERE paper_id=? AND kind='file' AND filename=? AND size=? AND content=?",
                                  (target, row['filename'], row['size'], row['content'])).fetchone()
        if exists is None:
            site.execute('INSERT INTO attachments (paper_id,'+fields+') VALUES (?,?,?,?,?,?,?,?)',
                         (target, *(row[name] for name in ATTACHMENT_FIELDS)))
            added += 1
    return added


def merge(database, source):
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    if digest != SOURCE_DIGEST:
        raise ValueError('历史论文快照与此发行包不匹配，数据保持原状。')
    source_uri = source.resolve(strict=True).as_uri()+'?mode=ro&immutable=1'
    site_uri = database.resolve(strict=True).as_uri()+'?mode=rw'
    with closing(sqlite3.connect(source_uri,uri=True)) as previous, \
         closing(sqlite3.connect(site_uri,uri=True,timeout=30)) as site, site:
        previous.row_factory = site.row_factory = sqlite3.Row
        previous.execute('PRAGMA query_only=ON')
        site.execute('PRAGMA foreign_keys=ON')
        site.execute('BEGIN IMMEDIATE')
        record = site.execute('SELECT value FROM metadata WHERE name=?',(RECEIPT_KEY,)).fetchone()
        if record is not None:
            receipt = json.loads(record[0])
            if receipt['sha256'] != digest:
                raise ValueError('此站点已有另一份来源记录，请核对安装包。')
            return None
        catalog = update_catalog(site, previous)
        papers, added = merge_papers(site, previous, catalog)
        attachments = merge_attachments(site, previous, papers)
        receipt = {'sha256':digest,'source_papers':len(papers),'added':added,
                   'matched':len(papers)-added,'attachments_added':attachments}
        site.execute('INSERT INTO metadata(name,value) VALUES(?,?)',
                     (RECEIPT_KEY,json.dumps(receipt,ensure_ascii=False,sort_keys=True)))
        return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', required=True, type=Path)
    parser.add_argument('--source', required=True, type=Path)
    args = parser.parse_args()
    result = merge(args.database, args.source)
    if result is None:
        print('本站已导入历史论文，保留后续编辑与删除记录。')
    else:
        print('历史论文合并完成：新增 {added}，已存在 {matched}，新增成果 {attachments_added}。'.format(**result))
    print('PAPERDESK_SEED_ADDED={}'.format(result['added'] if result else 0))


if __name__=='__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        raise SystemExit('历史论文未导入：'+str(error))
