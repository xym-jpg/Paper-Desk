#!/usr/bin/env python3
"""Publish a verified SQLite database and an Excel workbook from the same snapshot."""
import contextlib
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from zipfile import ZipFile

ROOT = Path('/home/Paper_Registration')
CHINA = timezone(timedelta(hours=8))
FORMAT = 'paperdesk-native-v1'
EXCEL_MODULE = 'wizard/native/app/excel_backup.py'


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def secure(path, *, directory=False):
    """Only root-controlled real directories/files can direct a root backup."""
    for p in [*reversed(path.parents), path]:
        info = p.lstat()
        correct_type = stat.S_ISDIR(info.st_mode) if directory or p != path else stat.S_ISREG(info.st_mode)
        need(correct_type and info.st_uid == 0 and not info.st_mode & 0o022,
             '目录或文件的所有者、权限或类型异常：' + str(p))


def sha(path):
    digest = hashlib.sha256()
    with path.open('rb') as reader:
        for data in iter(lambda: reader.read(1024 * 1024), b''):
            digest.update(data)
    return digest.hexdigest()


def read_json(path):
    secure(path)
    return json.loads(path.read_text('utf-8'))


def sync_dir(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write((json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n').encode('utf-8'))
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


@contextlib.contextmanager
def lock(path, *, wait):
    import fcntl
    descriptor = os.open(str(path), os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, 'r+') as handle:
        info = os.fstat(handle.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022,
             '维护锁文件归属异常：' + str(path))
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise RuntimeError('另一项登记台维护操作正在进行。') from exc
        yield


def backup_dir(state):
    location = state['options']['backup']
    path = Path(location['path'])
    need(path.is_absolute() and path.resolve() == path, '备份目录被重定向：' + str(path))
    if location['external'] is True:
        device = location['device']
        result = subprocess.run(['findmnt','--json','--output','TARGET,SOURCE','--target',str(path)],
                                check=True, stdout=subprocess.PIPE, text=True)
        matches = json.loads(result.stdout)['filesystems']
        need(len(matches) == 1 and matches[0]['target'] != '/' and
             {k:matches[0][k] for k in ('source','target')} == device and
             os.path.commonpath([str(path), device['target']]) == device['target'],
             '外部备份挂载点未挂载或来源已改变：' + str(path))
    else:
        need(location['external'] is False and path == ROOT/'backups', '本机备份目录与安装记录不符。')
    secure(path, directory=True)
    marker = path/'.paperdesk-native-owner'
    secure(marker)
    need(marker.read_text('utf-8').strip() == state['owner'], '备份目录没有本站的归属标记。')
    return path


def snapshot_as_service(source, output):
    """Run with the application's identity, including while SQLite opens WAL or SHM sidecars."""
    data_dir = source.parent
    need(data_dir.is_dir() and data_dir.resolve() == data_dir and source.is_file()
         and source.resolve() == source, '数据库不存在或路径异常：' + str(source))
    for suffix in ('-wal','-shm','-journal'):
        p = Path(str(source) + suffix)
        need(not os.path.lexists(p) or (p.is_file() and not p.is_symlink()), '数据库日志路径异常。')
    with tempfile.TemporaryDirectory(prefix='.paperdesk-snapshot-', dir=data_dir) as temp:
        snapshot = Path(temp)/'snapshot.sqlite3'
        with contextlib.closing(sqlite3.connect(source.as_uri()+'?mode=ro', uri=True, timeout=30)) as src, \
             contextlib.closing(sqlite3.connect(str(snapshot))) as dst:
            src.execute('PRAGMA trusted_schema=OFF')
            dst.execute('PRAGMA trusted_schema=OFF')
            src.backup(dst, pages=128, sleep=0.05)
            dst.execute('PRAGMA journal_mode=DELETE')
        with snapshot.open('rb') as stream:
            shutil.copyfileobj(stream,output,1024*1024)
        output.flush()


def copy_db(source, target):
    import pwd
    user = pwd.getpwnam('paperdesk-native')
    need(user.pw_uid > 0 and user.pw_gid > 0 and user.pw_dir == str(source.parent),
         '专用服务账号的身份或主目录不符合安装要求。')
    with target.open('xb') as output:
        child = os.fork()
        if not child:
            try:
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)
                snapshot_as_service(source,output)
            except BaseException as exc:
                print('无法复制在线数据库：'+str(exc),file=sys.stderr,flush=True)
                os._exit(1)
            os._exit(0)
        _, status = os.waitpid(child,0)
        need(os.WIFEXITED(status) and os.WEXITSTATUS(status)==0, '服务账号创建 SQLite 快照失败。')
    return validate_db(target)


def validate_db(target):
    # Immutable applies only to the completed standalone snapshot, never to the live DB.
    with contextlib.closing(sqlite3.connect(target.as_uri()+'?mode=ro&immutable=1',uri=True)) as dst:
        dst.execute('PRAGMA trusted_schema=OFF')
        need(dst.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
             and dst.execute('PRAGMA foreign_key_check').fetchone() is None, 'SQLite 完整性校验失败。')
        tables = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        need({'papers','metadata','attachments','category_admins'} <= tables, '备份缺少登记台数据表。')
        need(dst.execute("SELECT 1 FROM attachments WHERE kind='file' AND (content IS NULL OR length(content)<>size) LIMIT 1").fetchone() is None,
             '备份包含不完整的附件。')
        return {table:dst.execute('SELECT count(*) FROM '+table).fetchone()[0]
                for table in ('papers','attachments','category_admins')}


def exporter(state):
    path = ROOT/'release'/EXCEL_MODULE
    secure(path)
    need(sha(path) == state['files'][EXCEL_MODULE], 'Excel 导出程序与安装记录不一致。')
    spec = importlib.util.spec_from_file_location('paperdesk_native_workbook', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check_files(folder, state, day):
    manifest = read_json(folder/'manifest.json')
    expected = {'papers.sqlite3', '论文登记台_'+day+'.xlsx'}
    need(manifest['format'] == FORMAT and manifest['owner'] == state['owner']
         and manifest['day'] == day and set(manifest['sha256']) == expected, '备份归属或清单不匹配。')
    for name, expected_hash in manifest['sha256'].items():
        secure(folder/name)
        need(sha(folder/name) == expected_hash, '备份校验和不符：'+str(folder/name))
    return manifest



def readable(path, gid, *, directory=False):
    secure(path, directory=directory)
    os.chown(path,0,gid)
    os.chmod(path,0o750 if directory else 0o640)


def publish_access(folder, state):
    gid = state['identity'][1]
    need(isinstance(gid,int) and gid>0, '备份服务组无效。')
    manifest = read_json(folder/'manifest.json')
    day = manifest['day']
    need(re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',day) and manifest['owner']==state['owner']
         and set(manifest['sha256'])=={'papers.sqlite3','论文登记台_'+day+'.xlsx'},'归档清单无效。')
    for name in [*manifest['sha256'],'manifest.json']:
        readable(folder/name,gid)
    readable(folder,gid,directory=True)


def prepare_reader(state, seeded=False):
    """Expose only verified, finished archives to the service's protected download route."""
    gid = state['identity'][1]
    need(isinstance(gid,int) and gid>0, '备份服务组无效。')
    root = backup_dir(state)
    location = state['options']['backup']
    config_path = ROOT/'config/backup-sync.json'
    with lock(ROOT/'config/backup.lock',wait=True):
        previous = read_json(config_path) if os.path.lexists(config_path) else {}
        if previous:
            need(previous.get('owner') == state['owner'] and re.fullmatch('[a-f0-9]{64}',previous.get('token','')),
                 '现有备份同步凭据归属异常。')
        readable(root,gid,directory=True)
        readable(root/'.paperdesk-native-owner',gid)
        for group in ('daily','retire','deploy'):
            parent = root/group
            if not os.path.lexists(parent):
                continue
            readable(parent,gid,directory=True)
            pattern = r'[0-9]{4}-[0-9]{2}-[0-9]{2}' if group=='daily' else r'[0-9]{8}T[0-9]{6}Z-[a-f0-9]{10}'
            for path in parent.iterdir():
                if re.fullmatch(pattern,path.name):
                    secure(path,directory=True)
                    publish_access(path,state)
        # If this site has already published today's fixed daily snapshot, preserve it
        # and publish new, post-import data as a separate deployment snapshot.
        current = root/'daily'/datetime.now(CHINA).date().isoformat()
        if (seeded or not previous) and current.is_dir():
            snapshot(state,deploy=True)
        config = {'owner':state['owner'],'token':previous.get('token') or secrets.token_hex(32),
                  'path':str(root),'device':location['device']}
        write_json(config_path,config)
        readable(config_path,gid)
    return config


def snapshot(state, *, final=False, deploy=False):
    need(state.get('format') == FORMAT and re.fullmatch('[0-9a-f]{32}', state.get('owner','')), '未知安装记录。')
    root = backup_dir(state)
    today = datetime.now(CHINA).date()
    day = today.isoformat()
    group = root/('retire' if final else 'deploy' if deploy else 'daily')
    group.mkdir(mode=0o700, exist_ok=True)
    readable(group,state['identity'][1],directory=True)
    ticket = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+secrets.token_hex(5) if final or deploy else day
    folder = group/ticket
    if os.path.lexists(folder):
        check_files(folder,state,day)
        return folder
    # Keep the temp files and the final directory on the same mounted filesystem.
    with tempfile.TemporaryDirectory(prefix='.paperdesk-', dir=group) as tmp:
        batch = Path(tmp)/'snapshot'
        batch.mkdir(mode=0o700)
        db = batch/'papers.sqlite3'
        counts = copy_db(ROOT/'data/papers.sqlite3', db)
        excel = exporter(state).backup_for_day(db, today, batch)
        with ZipFile(excel) as z:
            need(z.testzip() is None and 'xl/workbook.xml' in z.namelist(), 'Excel 校验失败。')
        hashes = {p.name:sha(p) for p in (db,excel)}
        for p in (db,excel):
            with p.open('r+b') as handle:
                os.fsync(handle.fileno())
        write_json(batch/'manifest.json', {'format':FORMAT,'owner':state['owner'],'day':day,
                                           'counts':counts,'sha256':hashes})
        check_files(batch,state,day)
        need(backup_dir(state) == root, '备份路径已变化。')
        publish_access(batch,state)
        batch.rename(folder)
        sync_dir(group)
    return folder


def main():
    need(len(sys.argv) == 1 and sys.platform.startswith('linux') and os.geteuid()==0,
         '请在 Linux 上以 root 运行此备份命令。')
    os.umask(0o077)
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    state = read_json(ROOT/'config/install.json')
    with lock(ROOT/'config/backup.lock', wait=True):
        folder = snapshot(state)
    print('Excel 和含附件的 SQLite 备份已核验：'+str(folder), flush=True)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise SystemExit('备份未完成：'+str(exc))
