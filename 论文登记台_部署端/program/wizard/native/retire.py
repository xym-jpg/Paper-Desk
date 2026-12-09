#!/usr/bin/env python3
"""Uninstall verified native systemd registration, preserving site files and data."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

ROOT = Path('/home/Paper_Registration')
LEGACY_ROOT = Path('/opt/paperdesk-wizard')
UNITS = Path('/etc/systemd/system')
LOCK = Path('/run/paperdesk-native-install.lock')
APP = 'paperdesk-native.service'
BACKUP = 'paperdesk-native-backup.service'
TIMER = 'paperdesk-native-backup.timer'
NAMES = (APP, BACKUP, TIMER)
NATIVE = 'paperdesk-native-v1'
OFF = ('inactive','failed')


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def secure(path, directory=False):
    for p in [*reversed(path.parents), path]:
        st = p.lstat()
        right_type = stat.S_ISDIR(st.st_mode) if directory or p != path else stat.S_ISREG(st.st_mode)
        need(right_type and st.st_uid == 0 and not st.st_mode & 0o022,
             '路径归属、类型或权限异常：'+str(p))


def load_site(root):
    marker = root/'config/install.json'
    if not os.path.lexists(marker):
        return None
    secure(marker)
    result = json.loads(marker.read_text('utf-8'))
    need(isinstance(result,dict) and re.fullmatch('[0-9a-f]{32}',result.get('owner','')),
         '安装记录归属无效：'+str(marker))
    if result.get('format') == NATIVE:
        need(root == ROOT and isinstance(result.get('files'),dict), '原生安装记录异常。')
    else:
        need(result.get('format') == 1 and re.fullmatch('[0-9a-f]{64}',result.get('release','')),
             '安装标记没有匹配的发行记录：'+str(marker))
    return result


def backup_module(state):
    name = 'wizard/native/backup.py'
    path = ROOT/'release'/name
    secure(path)
    need(hashlib.sha256(path.read_bytes()).hexdigest() == state['files'][name],
         '备份程序与站点安装记录的指纹不符。')
    spec = importlib.util.spec_from_file_location('paperdesk_native_backup',path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def systemctl(*args, missing_ok=False):
    result = subprocess.run(['systemctl',*args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode and not (missing_ok and result.returncode == 4):
        raise RuntimeError('systemctl '+' '.join(args)+' 执行失败：'+result.stderr.strip())
    return result.stdout


def inspect(state):
    units = {}
    for name in NAMES:
        dest = UNITS/name
        report = systemctl('show','--property=LoadState,FragmentPath,DropInPaths,ActiveState',name,missing_ok=True)
        props = dict(l.split('=',1) for l in report.splitlines() if '=' in l)
        active = props.get('ActiveState','inactive')
        fragment = props.get('FragmentPath','')
        exists = os.path.lexists(dest)
        if exists:
            source = ROOT/'config/systemd'/name
            secure(dest)
            secure(source)
            template = source.read_bytes()
            marker = '# PaperDesk native owner: '+state['owner'] if state else ''
            need(state and marker.encode() in template.splitlines() and dest.read_bytes() == template,
                 '同名 systemd 文件的内容或归属不匹配：'+name)
            need(not fragment or Path(fragment)==dest, '同名服务运行自其他路径：'+name)
        else:
            need(not fragment and props.get('LoadState','not-found') == 'not-found' and active in OFF,
                 '发现其他位置的同名服务或运行实例：'+name)
        need(not props.get('DropInPaths'), '该服务包含额外配置，请先核对归属：'+name)
        units[name] = (exists,active)
    return units


def wait_backup():
    while True:
        status = systemctl('show','--property=ActiveState','--value',BACKUP,missing_ok=True).strip()
        if status in ('','inactive','failed'):
            return
        time.sleep(1)


def restore(backup, journal):
    for name in (APP,TIMER):
        if journal['before'].get(name):
            systemctl('start',name)
    journal['stage']='restored'
    backup.write_json(ROOT/'config/retirement.json',journal)


def cleanup(backup, state, journal):
    current = inspect(state)
    need(all(v[1] in OFF for v in current.values()), '服务正在运行或正在切换状态，尚未移除。')
    for name in (TIMER, APP):
        if current[name][0]:
            systemctl('disable',name)
    # A single reload also lets a retry finish an interrupted round of unlinks.
    for name in (TIMER,BACKUP,APP):
        if current[name][0]:
            (UNITS/name).unlink()
    systemctl('daemon-reload')
    need(not any(v[0] for v in inspect(state).values()), '仍有系统服务注册未移除。')
    journal['stage']='retired'
    backup.write_json(ROOT/'config/retirement.json',journal)
    (ROOT/'config/operational').unlink(missing_ok=True)
    backup.sync_dir(ROOT/'config')


def final_archive(backup, state, current, previous):
    journal_path = ROOT/'config/retirement.json'
    before = {name:current[name][1] not in OFF for name in (APP,TIMER)}
    if previous and previous['stage'] in ('prepared','archived'):
        before = previous['before']
    journal = {'owner':state['owner'],'stage':'prepared','before':before}
    backup.write_json(journal_path,journal)
    try:
        if current[TIMER][0] and current[TIMER][1] not in OFF:
            systemctl('stop',TIMER)
        if current[BACKUP][0]:
            wait_backup()
        with backup.lock(ROOT/'config/backup.lock',wait=True):
            if current[APP][0] and current[APP][1] not in OFF:
                systemctl('stop',APP)
            need(all(v[1] in OFF for v in inspect(state).values()), '无法确认论文服务已暂停写入。')
            print('正在生成本次卸载的 Excel 和完整 SQLite 备份。', flush=True)
            path = backup.snapshot(state,final=True)
            journal.update(stage='archived',archive=str(path))
            backup.write_json(journal_path,journal)
            cleanup(backup,state,journal)
    except BaseException:
        if journal['stage']=='prepared':
            print('最终备份未完成，正在恢复原运行状态。',file=sys.stderr,flush=True)
            restore(backup,journal)
        raise
    return journal


def ensure_upgrade_finished():
    need(not os.path.lexists(ROOT/'config/access-upgrade.json'),
         '站点升级尚未完成，请先用本次升级的管理员包重新运行 Deploy.cmd，再卸载。')


def native(action, state, backup):
    with backup.lock(LOCK,wait=False):
        ensure_upgrade_finished()
        need(load_site(ROOT) == state, '站点已变化，请重试。')
        # An interrupted unlink may leave stale systemd cache; reload only after checking provenance.
        path = ROOT/'config/retirement.json'
        journal = backup.read_json(path) if os.path.lexists(path) else None
        if journal:
            need(journal.get('owner') == state['owner'] and journal.get('stage') in
                 ('prepared','archived','retired','restored'), '先前卸载回执归属或格式异常。')
        if journal and journal['stage']=='archived' and action=='remove':
            systemctl('daemon-reload')
        units = inspect(state)
        db = ROOT/'data/papers.sqlite3'
        if journal and journal['stage']=='retired' and not any(v[0] for v in units.values()):
            if action=='remove':
                (ROOT/'config/operational').unlink(missing_ok=True)
            print('此站点已卸载，数据、配置及已有备份保留。',flush=True)
        elif not os.path.lexists(db) and not (ROOT/'config/operational').exists():
            need(not any(os.path.lexists(Path(str(db)+suffix)) for suffix in ('-wal','-shm','-journal'))
                 and all(v[1] in OFF for v in units.values()), '不完整安装仍有运行服务或数据库日志，请先检查原数据。')
            if action=='remove' and any(v[0] for v in units.values()):
                journal = {'owner':state['owner'],'before':{},'stage':'archived'}
                backup.write_json(path,journal)
                cleanup(backup,state,journal)
            print('首次部署尚未建立业务数据库；已核对服务归属，保留配置。',flush=True)
        else:
            need(db.is_file() and db.resolve()==db, '数据库缺失或路径异常；请先恢复原数据库。')
            backup.backup_dir(state)
            if action=='remove':
                journal = final_archive(backup,state,units,journal)
            else:
                print('已核对原生安装及服务归属。卸载将先生成最终备份。',flush=True)
        if journal and journal.get('archive'):
            print('归档目录：'+journal['archive'],flush=True)
        print('保留数据和账号配置：'+str(ROOT),flush=True)
        if (action=='remove' and state.get('access')=='employee-v1' and journal
                and journal.get('stage')=='retired' and not (ROOT/'config/operational').exists()):
            device = ROOT/'device-access/device_access.py'
            if os.path.lexists(device):
                secure(device)
                subprocess.run([sys.executable,'-I','-B',str(device),'disable'],check=True)
            print('PAPERDESK_RETIRE_SITE='+state['owner'],flush=True)
            port = state['options'].get('team_port')
            if type(port) is int and (port==443 or 1024 <= port <= 65535):
                print(f"PAPERDESK_RETIRE_ENDPOINT_V1={state['owner']}:{port}",flush=True)


def execute(action):
    need(sys.platform.startswith('linux') and os.geteuid()==0, '原生卸载需要服务器 root 权限。')
    os.umask(0o077)
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    state = load_site(ROOT)
    legacy = load_site(LEGACY_ROOT)
    need(not (legacy and os.path.lexists(ROOT)), '新旧路径同时存在，请先核对站点归属。')
    if legacy or (state and state['format']==1):
        runner = Path(__file__).resolve().parents[1]/'server/retire.py'
        need(runner.is_file(), '此站点由旧版 Compose 向导创建，请用旧版管理员包卸载。')
        # The old verifier rechecks the installed release fingerprint, Docker labels and unit ownership.
        os.execv(sys.executable, [sys.executable,'-I','-B',str(runner),action])
    if state:
        ensure_upgrade_finished()
        helper = ROOT/'release/wizard/native/backup.py'
        if os.path.lexists(helper):
            native(action,state,backup_module(state))
        else:
            need(not any(v[0] for v in inspect(state).values()) and
                 not os.path.lexists(ROOT/'data') and not os.path.lexists(ROOT/'config/operational'),
                 '备份程序缺失，请先用原管理员包恢复发行文件。')
            print('首装在复制发行文件前已中断，尚未创建服务或业务数据。',flush=True)
    else:
        if os.path.lexists(ROOT):
            secure(ROOT, directory=True)
            need(not any(ROOT.iterdir()), '该目录没有登记台安装标记且包含文件，已保留原状。')
        inspect(None)
        print('未发现已部署的登记台，目录保持原状。',flush=True)
    print('PAPERDESK_RETIRE_CHECK_OK' if action=='check' else 'PAPERDESK_RETIRE_OK', flush=True)


if __name__ == '__main__':
    try:
        need(len(sys.argv)==2 and sys.argv[1] in ('check','remove'), '用法：retire.py check|remove')
        execute(sys.argv[1])
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit('卸载未完成：'+str(exc))
