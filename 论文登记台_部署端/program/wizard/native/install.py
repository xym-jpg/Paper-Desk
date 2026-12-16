#!/usr/bin/env python3
"""Install and maintain the single-host native PaperDesk service on Linux."""
import contextlib
import fcntl
import grp
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata

ROOT = Path('/home/Paper_Registration')
CONFIG, RELEASE, DATA = (ROOT / name for name in ('config', 'release', 'data'))
LEGACY = Path('/opt/paperdesk-wizard')
UNITS = Path('/etc/systemd/system')
LOCK = Path('/run/paperdesk-native-install.lock')
USER = 'paperdesk-native'
APP_UNIT = USER + '.service'
BACKUP_UNIT = USER + '-backup.service'
TIMER = USER + '-backup.timer'
STAGE = Path(__file__).resolve().parents[2]
APP = 'wizard/native/app/native_site.py'
SEED = 'wizard/native/seed/previous-papers.sqlite3'
FILES = ('wizard/native/install.py', 'wizard/native/install.sh', 'wizard/native/backup.py',
         'wizard/native/probe.py', 'wizard/native/team_endpoint.py', 'wizard/native/device_access.py') + tuple('wizard/native/app/' + name for name in
         ('native_site.py', 'paper_app.py', 'attachments.py', 'category_auth.py', 'excel_backup.py',
          'employee_auth.py', 'backup_feed.py', 'paper_seed.py', 'paper_identity.py',
          'excel_import.py', 'paper-import.xlsx',
          'static/index.html', 'static/app.js', 'static/style.css', 'static/attachments.js',
          'static/attachments.css', 'static/login.html', 'static/login.css', 'static/login.js'))
ENV = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
       'HOME': '/root', 'LC_ALL': 'C.UTF-8'}
PYTHON = str(Path(sys.executable).resolve())
# Canonical JSON SHA-256 of the released v3 per-file manifest (not a version supplied by the client).
V3_MANIFEST = '941b08c90cecaeec214b24465ff95bbba8bccf1b65270b5d2c308944dc95c737'
V4_MANIFEST = 'caa64582fc31794ec0af971811d3ea8dc770fb80e10eccc74f40c4dc48b56c02'
V5_MANIFEST = '476bc4a47310c954e55edb1ec31b543679bd54f783a9ecd661d66f4824351c6c'
V6_MANIFEST = '1ee43c028e79e3cab863c17d9ddca605fae72187938a892008ece8c45c629026'
V9_MANIFEST = '27315553ed0ab4de4ca37a133fccff50ff480d4a682d7fc37f111fe6b03ab7a9'
# Windows packages 10 and 11 shipped the same native release.
V10_11_MANIFEST = 'c255090b080fbb75d547c32582eecdbd879a9fecb5cde00ec67e801914917992'
V12_MANIFEST = 'e9eef335720763a4f2f0d3d144e1d9e44797b4fd6da5dca0fb24667ddb8ad0e2'
SSH_COMPAT_MANIFEST = '0dd5edd7d5ae1225ff548a72eadd13137569f9d22302207ffd7a6f37a7858ffd'
SHARED_SSH_MANIFEST = 'd0cbc2d846581b54b602d8568415bbae5898dc50ef2433b8dd269e0312f9f62b'
PERSONAL_SSH_MANIFEST = '0c110885722e2099581c6899c88969bbff8a86fe0781c0540d028603145999b3'
# Employee-login bundles and both variants of the first Git release.
EMPLOYEE_LOGIN_V1_MANIFEST = '91bbac45e07bfa317749a0b57044ef2ee09e07ffce506a47843b0906d3ec5783'
GIT_INITIAL_MANIFEST = '30b655fb2ec1370cd5db3e36cfb3387715378ff574cee8a6b2442c0aad794aa5'
GIT_INITIAL_SEEDED_MANIFEST = '1e708eacef333f27ed958a447214922bdeace141a4bc70bad5e7322c6f058ffd'
CATALOG_LOGIN_MANIFEST = '920b93e8e368bde8f2123683385742e4befdef9dfd1f24528cb2c1803c07ad08'
TABLE_UPDATE_MANIFEST = '5f2de73ae5d72e236a717aedfcd1b51a8bd4767d5901d01b0b0ca907862dda4e'
TAGS_BUNDLE_MANIFEST = 'c3e2e9b889211ea434d82609263720f80e35f6654a271e003223b09d1041b125'
EMPLOYEE_BUNDLE_MANIFEST = '57f992e8ebc74543756e132cd401c6c1ef700c7412000133c1d272cdfdfcd573'
# Exact deployed bytes of the previous multi-topic Git release (b810c8f).
TOPICS_GIT_MANIFEST = '17c382d68985e8ead9efb4b561a46f97d1632279e0456430a159c4f44a3a3a09'
TOPICS_GIT_SEEDED_MANIFEST = '3428f1a8033164f0a0ce0966da7c8a94161270d4ac427b6cf823a83fae098575'
MODERN_RELEASES = (V9_MANIFEST, V10_11_MANIFEST, V12_MANIFEST, SSH_COMPAT_MANIFEST,
                   SHARED_SSH_MANIFEST, PERSONAL_SSH_MANIFEST,
                   EMPLOYEE_LOGIN_V1_MANIFEST, EMPLOYEE_BUNDLE_MANIFEST,
                   GIT_INITIAL_MANIFEST, GIT_INITIAL_SEEDED_MANIFEST,
                   CATALOG_LOGIN_MANIFEST, TABLE_UPDATE_MANIFEST, TAGS_BUNDLE_MANIFEST,
                   TOPICS_GIT_MANIFEST, TOPICS_GIT_SEEDED_MANIFEST)
KNOWN_RELEASES = (V3_MANIFEST, V4_MANIFEST, V5_MANIFEST, V6_MANIFEST) + MODERN_RELEASES
ACCESS = 'employee-v1'
DEFAULT_TEAM_PORT = 17443
DEFAULT_CIDRS = ['10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fd00::/8']


class Problem(RuntimeError):
    pass


def need(condition, message):
    if not condition:
        raise Problem(message)


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def regular(path):
    return path.is_file() and path.resolve() == path


def trusted_dir(path):
    for parent in [*reversed(path.parents), path]:
        st = parent.lstat()
        need(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
             '目录应由 root 管理且其他用户不可写：' + str(parent))


def trusted_file(path):
    trusted_dir(path.parent)
    st = path.lstat()
    need(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
         '文件归属或权限异常：' + str(path))


def file_write(path, value, mode=0o600, gid=0):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            os.fchown(stream.fileno(), 0, gid)
            stream.write(value.encode('utf-8') if isinstance(value, str) else value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        if os.path.lexists(name):
            os.unlink(name)


def record(path, value, mode=0o600, gid=0):
    file_write(path, json.dumps(value, ensure_ascii=False, sort_keys=True) + '\n', mode, gid)


def run(args, *, capture=False):
    return subprocess.run(list(map(str, args)), env=ENV, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def ctl(*args):
    return run(['systemctl', *args], capture=True).strip()


def active(unit):
    return subprocess.run(['systemctl', 'is-active', '--quiet', unit], env=ENV).returncode == 0


def environment():
    need(sys.platform.startswith('linux') and os.geteuid() == 0, '请使用 Linux root 或 sudo -n。')
    need(sys.version_info >= (3, 9), '原生安装需要 Python 3.9 或更新版本。')
    for command in ('systemctl', 'useradd', 'runuser', 'openssl'):
        need(shutil.which(command, path=ENV['PATH']), '缺少系统工具：' + command)
    ctl('show', '--property=Version', '--value')


def lock():
    return os.fdopen(os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), 'r+')


def backup_location(value):
    if value == '-':
        return {'path': str(ROOT/'backups'), 'external': False, 'device': None}
    path = Path(value)
    need(path.is_absolute() and path.is_dir() and path.resolve() == path
         and not any(ord(c) < 32 for c in value), '异机备份目录须为已挂载的绝对目录。')
    need(shutil.which('findmnt', path=ENV['PATH']), '异机备份需要 findmnt。')
    trusted_dir(path)
    st = path.stat()
    need(st.st_uid == 0 and not st.st_mode & 0o022, '异机备份目录应由 root 管理且其他用户不可写。')
    mounts = json.loads(run(['findmnt', '--json', '--output', 'TARGET,SOURCE', '--target', path],
                           capture=True))['filesystems']
    need(len(mounts) == 1 and mounts[0].get('target') not in (None, '/') and mounts[0].get('source')
         and os.path.commonpath((str(path), mounts[0]['target'])) == mounts[0]['target'],
         '请指定独立挂载文件系统上的备份目录。')
    return {'path': str(path), 'external': True,
            'device': {key: mounts[0][key] for key in ('source', 'target')}}


def parse_args(args):
    need(8 <= len(args) <= 12 and args[0] in ('check','deploy'), '部署参数无效。')
    action, raw_port, web, cert, key, _legacy_entry, admin, backup = args[:8]
    need(raw_port.isascii() and raw_port.isdecimal() and 1024 <= int(raw_port) <= 65535, '端口应在 1024–65535。')
    need(1 <= len(admin) <= 80 and admin == admin.strip()
         and not any(unicodedata.category(c).startswith('C') for c in admin), '分类管理员名称无效。')
    need(web == cert == key == '-', '本版只接受 SSH 成员入口。')
    snapshot = Path(args[8]).resolve(strict=True) if len(args) >= 9 and args[8] != '-' else None
    if snapshot:
        need(Path(args[8]).is_absolute() and regular(snapshot), '快照需要服务器上的绝对文件路径。')
        for suffix in ('-wal', '-journal'):
            extra = Path(str(snapshot) + suffix)
            need(not extra.exists() or not extra.stat().st_size, '快照仍有活动日志，请先导出一致性快照。')
        with snapshot.open('rb') as stream:
            need(stream.read(16) == b'SQLite format 3\0', '文件不是 SQLite 快照。')
        with contextlib.closing(sqlite3.connect(snapshot.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            need(conn.execute('PRAGMA quick_check').fetchone() == ('ok',), 'SQLite 快照完整性检查失败。')
            need(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='papers'").fetchone(),
                 '快照中未找到论文登记台数据表。')
    cidr_input = args[9] if len(args)>=10 else '-'
    need(cidr_input == '-', 'SSH 入口只绑定本机，不需要配置准入网段。')
    selected = args[10] if len(args)>=11 else '-'
    need(selected=='-' or (re.fullmatch(r'[1-9][0-9]{0,4}', selected)
         and valid_team_port(int(selected))), '本机 TLS 端口应为 443 或 1024–65535。')
    need(len(args) < 12 or args[11] in ('ssh-only','-'), '本版仅支持 SSH 入口。')
    opts = {'member_port': None, 'port': int(raw_port), 'web': '', 'crt': '-', 'key': '-',
            'admin': admin, 'backup': backup_location(backup), 'ssh_only': True,
            'team_port': None if selected=='-' else int(selected),
            'trusted_cidrs': ['127.0.0.1/32'], 'team_cidrs': ['127.0.0.1/32']}
    return action, opts, snapshot


def valid_team_port(port):
    return type(port) is int and (port==443 or 1024 <= port <= 65535)


def select_access(opts, state):
    previous = state['options'] if state else {}
    if opts['team_port'] is None:
        opts['team_port'] = previous.get('team_port', DEFAULT_TEAM_PORT)
    port = opts['team_port']
    need(valid_team_port(port), '安装记录中的 TLS 端口无效。')
    need(port != opts['port'], 'TLS 端口与本机维护端口冲突。')
    ssh = os.environ.get('SSH_CONNECTION', '').split()
    need(not (len(ssh)==4 and ssh[3].isdigit() and port==int(ssh[3])), 'TLS 端口与服务器 SSH 端口冲突。')


def load_state():
    trusted_dir(ROOT.parent)
    need(not (LEGACY/'config/install.json').is_file(), '检测到旧版容器站点；请先由管理员规划迁移。')
    if not os.path.lexists(ROOT):
        return None
    trusted_dir(ROOT)
    if not any(ROOT.iterdir()):
        return None
    marker = CONFIG/'install.json'
    need(regular(marker), '安装目录内已有文件，缺少原生安装记录；请保留原内容并核对。')
    trusted_file(marker)
    state = json.loads(marker.read_text(encoding='utf8'))
    need(state.get('format') == 'paperdesk-native-v1' and re.fullmatch('[a-f0-9]{32}', state.get('owner','')),
         '检测到其他安装；原生包不会接管原有容器或数据。')
    return state


def manifest():
    result = {}
    names = FILES + (SEED,) if os.path.lexists(STAGE/SEED) else FILES
    for name in names:
        path = STAGE/name
        need(regular(path), '部署文件缺失或被重定向：' + name)
        result[name] = sha(path)
    return result


def check_units(state):
    for name in (APP_UNIT, BACKUP_UNIT, TIMER):
        unit = UNITS/name
        # systemctl show succeeds for a not-found unit or returns code 4 on older systemd.
        found = subprocess.run(['systemctl', 'show', '-p', 'FragmentPath', '--value', name], env=ENV,
                               stdout=subprocess.PIPE, text=True)
        need(found.returncode in (0, 4), '无法核对 systemd 单元：' + name)
        fragment = found.stdout.strip()
        need(not fragment or Path(fragment) == unit, '同名服务已在其他位置注册：' + name)
        if os.path.lexists(unit) or fragment:
            canonical = CONFIG/'systemd'/name
            need(state and regular(unit) and regular(canonical), '同名 systemd 单元不属于当前站点：' + name)
            trusted_file(canonical)
            trusted_file(unit)
            need(unit.read_bytes() == canonical.read_bytes() and unit.read_text().startswith(
                '# PaperDesk native owner: ' + state['owner'] + '\n'), '同名服务内容发生变化：' + name)
        for directory in ('/etc/systemd/system', '/run/systemd/system', '/usr/lib/systemd/system'):
            overrides = Path(directory)/(name + '.d')
            need(not overrides.exists() or not any(overrides.iterdir()), '请先核对服务的 systemd 覆盖配置：' + name)


def check_ports(state, opts):
    owned = set()
    if state and active(APP_UNIT):
        owned.add(state['options']['port'])
        if state['options'].get('team_port'):
            owned.add(state['options']['team_port'])
        if state['options'].get('member_port'):
            owned.add(state['options']['member_port'])
        if state['options']['web']:
            owned.add(443)
    unit = UNITS/APP_UNIT
    if 443 in (opts['team_port'],opts.get('member_port')) and unit.exists():
        required = {'CapabilityBoundingSet=CAP_NET_BIND_SERVICE', 'AmbientCapabilities=CAP_NET_BIND_SERVICE'}
        need(required.issubset(unit.read_text().splitlines()), '现有 systemd 服务缺少监听 443 的授权。')
    for port in (opts['port'], opts['team_port']):
        if port in owned:
            continue
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as trial:
                trial.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                trial.bind(('127.0.0.1', port))
                trial.listen(1)
        except OSError as exc:
            raise Problem(f'服务器本机 TCP 端口 {port} 无法监听。({exc})') from exc


def service_uid():
    try:
        account = pwd.getpwnam(USER)
        group = grp.getgrnam(USER)
    except KeyError:
        return None
    need(account.pw_gid == group.gr_gid and account.pw_uid > 0 and group.gr_gid > 0
         and account.pw_dir == str(DATA) and account.pw_shell.endswith('/nologin'),
         '同名系统账号归属不匹配：' + USER)
    return [account.pw_uid, group.gr_gid]


def check_account(state):
    try:
        existing = pwd.getpwnam(USER)
    except KeyError:
        existing = None
    try:
        group = grp.getgrnam(USER)
    except KeyError:
        group = None
    if existing or group:
        need(state and existing and group, '发现已有同名系统账号或组，拒绝接管：' + USER)
        identity = service_uid()
        need(state.get('identity') in (None, identity) and not group.gr_mem
             and existing.pw_gid in os.getgrouplist(USER, existing.pw_gid)
             and len(set(os.getgrouplist(USER, existing.pw_gid))) == 1,
             '专用服务账号的身份或组已变更。')
    else:
        need(not state or not state.get('identity'), '原生站点的服务账号缺失；请恢复原账号。')


def ensure_account(state):
    if service_uid() is None:
        shell = shutil.which('nologin', path=ENV['PATH'])
        need(shell, '未找到 nologin。')
        run(['useradd', '--system', '--user-group', '--home-dir', DATA, '--no-create-home',
             '--shell', shell, USER])
    check_account(state)
    ids = service_uid()
    need(ids, '无法确认系统账号。')
    if state.get('identity') != ids:
        state['identity'] = ids
        record(CONFIG/'install.json', state)
    return ids


def create_state(opts, fingerprint, snapshot_hash):
    state = {'format':'paperdesk-native-v1', 'access':ACCESS, 'owner':secrets.token_hex(16), 'options':opts,
             'snapshot':snapshot_hash, 'files':fingerprint}
    ROOT.mkdir(mode=0o755,exist_ok=True)
    trusted_dir(ROOT)
    need(not any(ROOT.iterdir()), '目标目录已有内容，已停止安装。')
    with tempfile.TemporaryDirectory(dir=ROOT, prefix='.install-') as temp:
        prepared = Path(temp)/'config'
        prepared.mkdir(mode=0o700)
        record(prepared/'install.json', state)
        prepared.rename(CONFIG)
    return state


def verify_release(folder, files, *, exact=False):
    trusted_dir(folder)
    for name,digest in files.items():
        trusted_file(folder/name)
        need(sha(folder/name)==digest, '发行文件校验失败：' + name)
    if exact:
        paths = {folder/name for name in files}
        dirs = {d for path in paths for d in path.parents}
        for path in folder.rglob('*'):
            need(path in paths or (path in dirs and path.is_dir() and not path.is_symlink()),
                 '程序目录中有未登记文件，已保留现场：' + str(path))


def copy_release(dest, files):
    for name in files:
        path = dest/name
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(STAGE/name,path)
        path.chmod(0o600 if name==SEED else 0o644)
        need(sha(path)==files[name], '发行文件在复制期间发生变化。')
    for directory,_,_ in os.walk(dest):
        Path(directory).chmod(0o755)


def install_release(state):
    if not os.path.lexists(RELEASE):
        with tempfile.TemporaryDirectory(dir=ROOT,prefix='.release-') as temp:
            dest = Path(temp)/'release'
            copy_release(dest, state['files'])
            dest.rename(RELEASE)
    verify_release(RELEASE, state['files'])


def prepare_dirs(state):
    uid,gid = state['identity']
    os.chmod(ROOT,0o751)
    os.chown(CONFIG,0,gid)
    os.chmod(CONFIG,0o750)
    for name in ('runtime','runtime/tls','systemd'):
        path = CONFIG/name
        path.mkdir(mode=0o750,exist_ok=True)
        trusted_dir(path)
        os.chown(path,0,gid)
        path.chmod(0o750)
    if not os.path.lexists(DATA):
        need(not (CONFIG/'first-admin').exists(), '原站点的数据目录缺失；请恢复完整备份。')
        DATA.mkdir(mode=0o700)
        os.chown(DATA,uid,gid)
    st = DATA.lstat()
    need(stat.S_ISDIR(st.st_mode) and st.st_uid == uid and st.st_gid == gid
         and not st.st_mode & 0o077, '站点数据目录归属或权限异常。')


def check_backup(state, opts, create=False):
    location = opts['backup']
    path = Path(location['path'])
    if not os.path.lexists(path):
        need(not location['external'], '外部备份挂载点不存在。')
        if not create:
            return
        path.mkdir(mode=0o700)
    st = path.lstat()
    need(path.resolve()==path and stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
         '备份目录归属不匹配。')
    marker = path/'.paperdesk-native-owner'
    if os.path.lexists(marker):
        need(state and regular(marker) and marker.stat().st_uid==0 and not marker.stat().st_mode & 0o022
             and marker.read_text(encoding='ascii').strip()==state['owner'], '备份目录归属不匹配。')
    else:
        need(all(x.name == 'lost+found' for x in path.iterdir()), '备份目录已含其他文件，请使用专用空目录。')
        if create:
            file_write(marker,state['owner']+'\n')


def service_definitions(state):
    # Keep the installed unit definition stable, including support for an existing local TLS port 443.
    header = '# PaperDesk native owner: ' + state['owner'] + '\n'
    app = f"""[Unit]
Description=PaperDesk paper registration
After=network.target
RequiresMountsFor={ROOT}

[Service]
Type=simple
User={USER}
Group={USER}
WorkingDirectory={DATA}
ExecStart={PYTHON} -I -B {RELEASE/APP} serve --root {ROOT}
Restart=on-failure
RestartSec=3s
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ReadWritePaths={DATA}
ProtectKernelTunables=yes
ProtectControlGroups=yes
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
AmbientCapabilities=CAP_NET_BIND_SERVICE

[Install]
WantedBy=multi-user.target
"""
    backup = f"""[Unit]
Description=PaperDesk SQLite and Excel backup
RequiresMountsFor={ROOT}

[Service]
Type=oneshot
User=root
Group=root
UMask=0077
PrivateTmp=yes
WorkingDirectory={ROOT}
ExecStart={PYTHON} -I -B {RELEASE/'wizard/native/backup.py'}
"""
    timer = f"""[Unit]
Description=PaperDesk daily backup

[Timer]
OnCalendar=*-*-* 02:15:00 Asia/Shanghai
Persistent=true
Unit={BACKUP_UNIT}

[Install]
WantedBy=timers.target
"""
    return {name: header+value for name,value in
            ((APP_UNIT,app),(BACKUP_UNIT,backup),(TIMER,timer))}


def install_units(state):
    for name,value in service_definitions(state).items():
        canonical, dest = CONFIG/'systemd'/name, UNITS/name
        for path in (canonical, dest):
            if os.path.lexists(path):
                trusted_file(path)
                need(path.read_text()==value, '服务文件与安装记录不匹配：'+str(path))
            else:
                file_write(path,value,0o644)
    ctl('daemon-reload')


def runtime(action, *args, service=False):
    cmd = [PYTHON,'-I','-B',RELEASE/APP,action,'--root',ROOT,*args]
    if service:
        cmd = ['runuser','-u',USER,'--',*cmd]
    run(cmd)


def site_config(opts,gid):
    if opts['web']:
        for src, name in [('crt','tls.crt'),('key','tls.key')]:
            file_write(CONFIG/'runtime/tls'/name,Path(opts[src]).read_bytes(),0o640,gid)
    record(CONFIG/'site.json', public_settings(opts),0o640,gid)


def initialize_data(state,snapshot):
    uid,gid = state['identity']
    db = DATA/'papers.sqlite3'
    snapshot_done = CONFIG/'snapshot-loaded'
    if state['snapshot'] and not snapshot_done.exists():
        need(snapshot and sha(snapshot)==state['snapshot'], '请再次指定同一份旧版快照。')
        need(not (CONFIG/'first-admin').exists(), '原站点已有数据，拒绝二次导入。')
        if os.path.lexists(db):
            need(regular(db) and sha(db)==state['snapshot'], '数据库已变化，拒绝覆盖。')
        else:
            # Stage outside the service-writable data directory; publish without replacing any existing DB.
            with tempfile.TemporaryDirectory(dir=ROOT) as temp:
                staged = Path(temp)/'snapshot'
                shutil.copyfile(snapshot,staged)
                need(sha(staged)==state['snapshot'],'复制快照校验失败。')
                staged.chmod(0o600)
                os.chown(staged,uid,gid)
                os.link(staged,db)
        file_write(snapshot_done,state['snapshot']+'\n')
    if (CONFIG/'first-admin').exists() or (CONFIG/'operational').exists():
        need(regular(db) and db.stat().st_uid == uid and db.stat().st_size>0,
             '站点数据库缺失或文件归属异常，请从备份恢复。')
    runtime('init',service=True)
    if not (CONFIG/'first-admin').exists():
        print('初始化分类管理员：'+state['options']['admin'],flush=True)
        runtime('category-admin',state['options']['admin'],service=True)
        file_write(CONFIG/'first-admin','1\n')


def native_module(name):
    module_path = RELEASE/'wizard/native'/(name + '.py')
    spec = importlib.util.spec_from_file_location('paperdesk_native_' + name, module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def team_certificate(gid):
    return native_module('team_endpoint').ensure_certificate(CONFIG, gid)


def merge_seed(gid):
    seed = RELEASE/SEED
    if not os.path.lexists(seed):
        return 0
    trusted_file(seed)
    os.chown(seed,0,gid)
    os.chmod(seed,0o640)
    command = ['runuser','-u',USER,'--',PYTHON,'-I','-B',RELEASE/'wizard/native/app/paper_seed.py',
               '--database',DATA/'papers.sqlite3','--source',seed]
    output = run(command, capture=True).splitlines()
    count = re.fullmatch(r'PAPERDESK_SEED_ADDED=([0-9]+)', output[-1] if output else '')
    need(count, '历史论文合并未返回结果。')
    for line in output[:-1]:
        print(line, flush=True)
    return int(count.group(1))


def probe(opts):
    native_module('probe').verify_gateway(opts, CONFIG,timeout=45)


def wrappers():
    for name, action in [('category-admin','category-admin'), ('status','status')]:
        body = '#!/bin/sh\nexec '+PYTHON+' -I -B '+str(RELEASE/'wizard/native/install.py')+' '+action+' "$@"\n'
        path = ROOT/name
        if os.path.lexists(path):
            trusted_file(path)
            need(path.read_text()==body,'运维入口已变更：'+str(path))
        else:
            file_write(path,body,0o700)


def files_id(files):
    payload = json.dumps(files, sort_keys=True, separators=(',', ':')).encode()
    return hashlib.sha256(payload).hexdigest()


def previous_release(state):
    return state is not None and files_id(state['files']) in KNOWN_RELEASES


def public_settings(opts):
    public = {key: opts[key] for key in ('port','web','trusted_cidrs','team_port','team_cidrs')}
    if opts.get('member_port') is not None:
        public['member_port'] = opts['member_port']
    if opts.get('ssh_only') is True:
        public['ssh_only'] = True
    return public


def upgrade_journal(state, files):
    path = CONFIG/'access-upgrade.json'
    if not os.path.lexists(path):
        return None
    trusted_file(path)
    job = json.loads(path.read_text(encoding='utf8'))
    old = job['old']
    need(state and previous_release(old) and old['owner']==state['owner'] and job['target']==files_id(files)
         and re.fullmatch('[a-f0-9]{24}', job['token']), '升级记录与本包或当前站点不匹配。')
    trusted_dir(upgrade_dir(job))
    return job


def upgrade_dir(job):
    return ROOT/('.access-upgrade-' + job['token'])


def finish_upgrade(job):
    # After removing the journal, the installed release and manifest are self-consistent.
    (CONFIG/'access-upgrade.json').unlink()
    shutil.rmtree(upgrade_dir(job), ignore_errors=True)


def snapshot_before_upgrade(state):
    # The original program is pinned and has just passed a full on-disk manifest check.
    spec = importlib.util.spec_from_file_location('paperdesk_upgrade_backup', RELEASE/'wizard/native/backup.py')
    backup = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(backup)
    with backup.lock(CONFIG/'backup.lock', wait=True):
        path = backup.snapshot(state,final=True)
    print('升级前已校验数据库和 Excel 快照：' + str(path), flush=True)
    return str(path)


# Member preparation only publishes these runtime files. The issuer's private key is
# never generated or changed by prepare. A valid existing TLS pair is reused.
UPGRADE_RUNTIME = ('config/runtime/team/tls.crt', 'device-access/device_access.py',
                   'device-access/device-shell', 'device-access/route.json',
                   'device-access/.ssh/authorized_keys')


def snapshot_runtime(stage):
    versions = {}
    for index, name in enumerate(UPGRADE_RUNTIME):
        path = ROOT/name
        if os.path.lexists(path):
            trusted_file(path)
            st = path.stat()
            copy = stage/('runtime-' + str(index))
            file_write(copy, path.read_bytes())
            versions[name] = [sha(copy), stat.S_IMODE(st.st_mode), st.st_gid]
    return versions


def restore_runtime(job):
    stage = upgrade_dir(job)
    for index, name in enumerate(UPGRADE_RUNTIME):
        path = ROOT/name
        before = job['runtime'].get(name)
        exists = os.path.lexists(path)
        if exists:
            trusted_file(path)
        if before is not None:
            digest, mode, gid = before
            copy = stage/('runtime-' + str(index))
            trusted_file(copy)
            need(sha(copy) == digest, '升级前保存的运行文件校验失败：' + name)
            if (not exists or sha(path) != digest or stat.S_IMODE(path.stat().st_mode) != mode
                    or path.stat().st_gid != gid):
                file_write(path, copy.read_bytes(), mode, gid)
        elif exists and name in ('device-access/route.json', 'device-access/.ssh/authorized_keys'):
            # A newly prepared account is site-owned and can be reused on retry.
            # It has no active route or grants after rolling back a personal site.
            path.unlink()


def rollback_upgrade(job, files):
    # No database replacement: an additive migration and any completed writes survive rollback.
    previous = job['old']
    stage = upgrade_dir(job)
    prior = stage/'previous'
    for unit in (TIMER,APP_UNIT):
        if active(unit):
            ctl('stop',unit)
    if os.path.lexists(prior):
        verify_release(prior, previous['files'],exact=True)
    if os.path.lexists(RELEASE) and (prior.exists() or not job['had_release']):
        verify_release(RELEASE, files,exact=True)
        RELEASE.rename(stage/'rejected')
    if prior.exists():
        prior.rename(RELEASE)
    if job['had_release']:
        verify_release(RELEASE, previous['files'],exact=True)
    if job['old_site'] is not None:
        gid = previous['identity'][1]
        record(CONFIG/'site.json',job['old_site'],0o640,gid)
    pending = CONFIG/'pending-https.json'
    if os.path.lexists(pending):
        trusted_file(pending)
        pending.unlink()
    restore_runtime(job)
    record(CONFIG/'install.json',previous)
    for unit in job['running']:
        ctl('start',unit)
    finish_upgrade(job)
    return previous


def run_member_helper(tree, operation):
    env = ENV.copy()
    if 'SSH_CONNECTION' in os.environ:
        # sshd -T -C uses the actual peer when evaluating Match Address rules.
        env['SSH_CONNECTION'] = os.environ['SSH_CONNECTION']
    subprocess.run([PYTHON, '-I', '-B', tree/'wizard/native/device_access.py', operation],
                   env=env, check=True)


def prepare_member_access():
    run_member_helper(RELEASE, 'member-prepare')


def upgrade_previous(state, files, opts):
    had_release = os.path.lexists(RELEASE)
    if had_release:
        verify_release(RELEASE,state['files'],exact=True)
    props = CONFIG/'site.json'
    old_site = None
    if os.path.lexists(props):
        trusted_file(props)
        old_site = json.loads(props.read_text(encoding='utf8'))
        expected = {k:state['options'][k] for k in ('port','web')}
        version = files_id(state['files'])
        if version in (V5_MANIFEST, V6_MANIFEST) + MODERN_RELEASES:
            expected = public_settings(state['options'])
        elif version == V4_MANIFEST:
            expected['trusted_cidrs'] = state['options']['trusted_cidrs']
        need(old_site==expected, '旧站点访问配置与安装记录不同。')
    db = DATA/'papers.sqlite3'
    db_exists = os.path.lexists(db)
    need(not db_exists or (had_release and state.get('identity') and regular(db)
         and db.stat().st_uid == state['identity'][0]), '原站点数据库或服务账号归属异常。')
    need(db_exists or not ((CONFIG/'operational').exists() or (CONFIG/'first-admin').exists()),
         '旧站点原数据库缺失，请先恢复。')
    need(not (CONFIG/'pending-https.json').exists(), '旧站点有未完成的 HTTPS 变更，请先用原包完成。')
    job = {'token':secrets.token_hex(12), 'target':files_id(files), 'old':state,
           'running':[u for u in (APP_UNIT,TIMER) if active(u)], 'old_site':old_site, 'had_release':had_release}
    stage = upgrade_dir(job)
    stage.mkdir(mode=0o700)
    try:
        job['runtime'] = snapshot_runtime(stage)
        copy_release(stage/'next',files)
        record(CONFIG/'access-upgrade.json',job)
    except BaseException:
        shutil.rmtree(stage)
        raise
    migrated = dict(state, access=ACCESS, files=files, options=dict(state['options']))
    migrated['options'].pop('entry',None)
    for key in ('web','crt','key','trusted_cidrs','team_cidrs','team_port','member_port','ssh_only'):
        migrated['options'][key] = opts[key]
    try:
        for unit in reversed(job['running']):
            ctl('stop',unit)
        if db_exists:
            source_version = files_id(state['files'])
            if source_version in MODERN_RELEASES:
                archive_key = 'pre_upgrade_backup'
            elif source_version in (V5_MANIFEST,V6_MANIFEST):
                archive_key = 'pre_port_backup'
            else:
                archive_key = 'pre_employee_backup'
            migrated[archive_key] = snapshot_before_upgrade(state)
        if had_release:
            RELEASE.rename(stage/'previous')
        (stage/'next').rename(RELEASE)
        if old_site is not None:
            migrated['team_pin'] = team_certificate(state['identity'][1])
            record(props, public_settings(migrated['options']),0o640,state['identity'][1])
        record(CONFIG/'install.json',migrated)
    except BaseException:
        print('正在恢复升级前的程序和访问设置。',file=sys.stderr,flush=True)
        rollback_upgrade(job,files)
        raise
    return migrated, job


def check_settings(state, opts, snapshot, files):
    if not state:
        return False
    need(state['files'] == files or previous_release(state), '发行文件与已知版本不匹配，保留原站点。')
    old = dict(state['options'])
    old.pop('entry', None)
    # These settings belong to the member transport. Older releases can have public
    # HTTPS aliases, certificate paths or a wider network policy. All are retired
    # in one restart, with the verified old configuration kept by upgrade_journal.
    access_fields = {'web','crt','key','trusted_cidrs','team_cidrs','team_port','member_port','ssh_only'}
    previous_static = {k:v for k,v in old.items() if k not in access_fields}
    requested_static = {k:v for k,v in opts.items() if k not in access_fields}
    need(previous_static == requested_static, '请沿用本站原有的维护端口、分类管理员和备份目录。')
    if snapshot:
        need(sha(snapshot)==state['snapshot'], '当前快照与已登记快照不一致。')
    elif state['snapshot']:
        need((CONFIG/'snapshot-loaded').exists(),'请提供安装时使用的同一份 SQLite 快照以继续。')
    journal = CONFIG/'retirement.json'
    if os.path.lexists(journal):
        trusted_file(journal)
        retirement = json.loads(journal.read_text(encoding='utf8'))
        need(retirement.get('owner') == state['owner'] and retirement.get('stage') in ('restored','retired'),
             '卸载尚未完成，请用 Uninstall.cmd 完成原操作后再恢复。')
    return any(old.get(key) != opts.get(key) for key in access_fields)


def preflight(action, opts, state, job, snapshot, files):
    select_access(opts,state)
    change_access = check_settings(state,opts,snapshot,files)
    check_account(state)
    check_units(state)
    check_backup(state,opts)
    pending = CONFIG/'pending-https.json'
    interrupted_access = os.path.lexists(pending)
    if interrupted_access:
        trusted_file(pending)
        need(state and state.get('access')==ACCESS,
             '旧站点有未完成的入口变更，请用对应的原部署包恢复。')
    if action=='deploy' and interrupted_access:
        # A crashed trial may own the proposed port. Restore the committed
        # configuration before checking if that port is free for the new trial.
        verify_release(RELEASE, state['files'])
        site_config(state['options'], state['identity'][1])
        ctl('restart',APP_UNIT)
        probe(state['options'])
        pending.unlink()
    if action=='deploy' or not (job or interrupted_access):
        check_ports(state,opts)
    if previous_release(state) and not job and os.path.lexists(RELEASE):
        verify_release(RELEASE, state['files'],exact=True)
    # A failed SSH policy check should be reported while the old site is still running.
    run_member_helper(STAGE, 'member-check')
    return change_access, interrupted_access


def bootstrap(args):
    environment()
    action, opts, snapshot = parse_args(args)
    files = manifest()
    with lock() as held:
        fcntl.flock(held.fileno(),fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = load_state()
        job = upgrade_journal(state, files)
        if job and action=='deploy':
            check_account(state)
            check_units(state)
            if state.get('access')!=ACCESS or state['files']!=files:
                state = rollback_upgrade(job,files)
                job = None
        try:
            if job and action=='deploy':
                verify_release(RELEASE, files, exact=True)
            change_access, interrupted_access = preflight(action, opts, state, job, snapshot, files)
        except BaseException:
            if job and action=='deploy':
                rollback_upgrade(job, files)
            raise
        if action=='check':
            if job or interrupted_access:
                print('检测到未完成的入口变更；部署时先恢复原设置，再检查目标端口。')
            elif previous_release(state):
                print('已识别原生站点。部署将沿用当前数据库，先校验快照，再更新为只监听服务器回环地址的 SSH 入口。')
            print('已检查 Python、SQLite、systemd、服务账号、安装目录和备份目录。')
            print('PAPERDESK_CHECK_OK')
            return
        if previous_release(state):
            state, job = upgrade_previous(state, files, opts)
            change_access = False
        if not state:
            state = create_state(opts,files,sha(snapshot) if snapshot else None)
        try:
            complete_deploy(state, opts, snapshot, change_access)
        except BaseException:
            if job:
                print('正在恢复升级前的程序和访问设置。',file=sys.stderr,flush=True)
                rollback_upgrade(job, files)
            raise
        if job:
            finish_upgrade(job)
            print('已更新论文登记台，原数据库、附件与分类管理员继续使用。',flush=True)
        print('原生 systemd 部署完成。安装目录：'+str(ROOT)+'；备份目录：'+opts['backup']['path'])
        print('PAPERDESK_DEPLOY_OK')


def complete_deploy(state, opts, snapshot, change_access):
    ensure_account(state)
    install_release(state)
    prepare_dirs(state)
    check_backup(state,opts,create=True)
    install_units(state)
    gid = state['identity'][1]
    pin = team_certificate(gid)
    pin_changed = state.get('team_pin') != pin
    original = state['options']
    initialized = (CONFIG/'site.json').exists()
    if not initialized:
        site_config(original,gid)
    else:
        trusted_file(CONFIG/'site.json')
        loaded = json.loads((CONFIG/'site.json').read_text(encoding='utf8'))
        need(loaded==public_settings(original), '已保存的站点配置与安装记录不同。')
    initialize_data(state,snapshot)
    added = merge_seed(gid)
    native_module('backup').prepare_reader(state, seeded=bool(added))
    wrappers()
    if pin_changed and active(APP_UNIT):
        ctl('restart',APP_UNIT)
    ctl('enable','--now',APP_UNIT)
    probe(original)
    if change_access:
        pending = CONFIG/'pending-https.json'
        record(pending,opts)
        try:
            site_config(opts,gid)
            ctl('restart',APP_UNIT)
            probe(opts)
            state['options'] = opts
            record(CONFIG/'install.json',state)
        except BaseException:
            print('访问配置未完成，正在恢复原有访问设置。',file=sys.stderr,flush=True)
            site_config(original,gid)
            ctl('restart',APP_UNIT)
            probe(original)
            pending.unlink()
            raise
        pending.unlink()
    state['team_pin'] = pin
    record(CONFIG/'install.json',state)
    ctl('start',BACKUP_UNIT)
    ctl('enable','--now',TIMER)
    need(active(APP_UNIT) and active(TIMER), '服务或备份定时器尚未运行。')
    if not (CONFIG/'operational').exists():
        file_write(CONFIG/'operational',secrets.token_hex(16)+'\n')
    (CONFIG/'retirement.json').unlink(missing_ok=True)
    prepare_member_access()


def admin_receipt(action, state):
    need(state.get('access') == ACCESS and active(APP_UNIT), '请先完成工号版部署并启动站点。')
    if action=='client-info':
        cert = CONFIG/'runtime/team/tls.crt'
        trusted_file(cert)
        pin = native_module('team_endpoint').certificate_pin(CONFIG)
        need(pin==state.get('team_pin') and valid_team_port(state['options'].get('team_port')),
             '团队入口的证书与部署记录不一致，请重新部署核验。')
        opts = state['options']
        print(f"PAPERDESK_TEAM_V1={opts['team_port']}:{pin}")
        return
    path = CONFIG/'backup-sync.json'
    trusted_file(path)
    cfg = json.loads(path.read_text(encoding='utf8'))
    need(cfg.get('owner')==state['owner'] and re.fullmatch(r'[0-9a-f]{64}',cfg.get('token','')),
         '备份同步凭据与站点记录不匹配。')
    print('PAPERDESK_BACKUP_V1=' + cfg['owner'] + ':' + cfg['token'])


def management(args):
    environment()
    with lock() as held:
        fcntl.flock(held.fileno(),fcntl.LOCK_EX)
        state=load_state()
        need(state and (CONFIG/'operational').exists(), '请先部署或恢复站点。')
        check_account(state)
        if args in (['client-info'], ['backup-info']):
            verify_release(RELEASE, state['files'])
            admin_receipt(args[0],state)
            return
        if args==['status']:
            print(ctl('show','--property=Id,ActiveState,SubState',APP_UNIT,TIMER))
            return
        if args[:1] == ['entry-user']:
            raise Problem('本版使用工号登记，分类管理请使用 category-admin。')
        need(args == ['category-admin','list'] or (len(args)==3 and args[1] in ('set','remove')),
             '用法：category-admin list 或 category-admin set|remove 用户名')
        runtime('category-admin','--action',*args[1:],service=True)


def main(args):
    os.umask(0o077)
    if args[:1] in (['entry-user'],['category-admin'],['status'],['client-info'],['backup-info']):
        management(args)
    else:
        bootstrap(args)


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except BlockingIOError:
        sys.exit('另一项部署或维护操作仍在执行，请稍后重试。')
    except (RuntimeError,OSError,ValueError,KeyError,sqlite3.Error,subprocess.SubprocessError) as error:
        sys.exit('操作未完成：'+str(error))
    except KeyboardInterrupt:
        sys.exit('操作已中断，可以使用相同设置重试。')
