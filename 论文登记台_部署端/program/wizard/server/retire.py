#!/usr/bin/env python3
"""Retire one verified PaperDesk wizard installation while keeping its data and credentials."""
import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from zipfile import BadZipFile, ZipFile

INSTALL_ROOT = Path('/home/Paper_Registration')
LEGACY_ROOT = Path('/opt/paperdesk-wizard')


def installed_root():
    if not os.path.lexists(INSTALL_ROOT) and (LEGACY_ROOT / 'config/install.json').is_file():
        return LEGACY_ROOT
    return INSTALL_ROOT


ROOT = installed_root()
CONFIG = ROOT / 'config'
RELEASE = ROOT / 'release'
LOCK = Path('/run/paperdesk-wizard-install.lock')
UNITS = Path('/etc/systemd/system')
PROJECT = 'paperdesk-wizard'
LABEL = 'io.paperdesk.wizard.owner'
VOLUME = PROJECT + '_pgdata'
SERVICE = PROJECT + '-backup.service'
TIMER = PROJECT + '-backup.timer'
JOURNAL = CONFIG / 'retirement.json'
TICKET = re.compile(r'retire-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}')
SERVICES = ('edge', 'app', 'db')
# The original wizard stored a digest over this ordered deployment manifest.
# This standalone maintenance payload deliberately stays outside that manifest.
MANIFEST = (
    ['Dockerfile', '.dockerignore', 'requirements.txt', 'compose/edge-user.py', 'compose/init-local.sh',
     'ops/backup-postgres.sh'] +
    ['app/' + name for name in ('server.py', 'pgstore.py', 'attachments.py', 'category_auth.py',
     'manage_category_admins.py', 'excel_job.py', 'business_workbook.py', 'migrate_sqlite.py', 'seed.json')] +
    ['app/static/' + name for name in ('index.html', 'style.css', 'app.js', 'attachments.js', 'attachments.css')] +
    ['wizard/server/' + name for name in ('install.sh', 'bootstrap.py', 'probe.py', 'compose.yaml', 'https.yaml',
     'Caddyfile', 'backup-run.sh', SERVICE, TIMER)]
)


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def log(message):
    print(message, flush=True)


def environment():
    return {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
            'HOME': '/root', 'LC_ALL': 'C.UTF-8', 'DOCKER_HOST': 'unix:///var/run/docker.sock'}


def command(args, *, accepted=(0,), capture=True):
    result = subprocess.run([str(x) for x in args], env=environment(), text=True,
                            stdout=subprocess.PIPE if capture else None)
    require(result.returncode in accepted, '命令未完成（{}）：{}'.format(result.returncode, ' '.join(map(str,args[:5]))))
    return (result.stdout or '').strip()


def secure_path(path, regular=True):
    """Reject symlinks and non-root-writable path components before loading installed code."""
    for item in [*reversed(path.parents), path]:
        st = item.lstat()
        want_dir = item != path or not regular
        require((stat.S_ISDIR(st.st_mode) if want_dir else stat.S_ISREG(st.st_mode))
                and st.st_uid == 0 and not st.st_mode & 0o022, '路径归属或权限无法验证：' + str(item))


def sha256(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''):
            h.update(block)
    return h.hexdigest()


def trusted_install():
    marker = CONFIG / 'install.json'
    secure_path(marker)
    saved = json.loads(marker.read_text(encoding='utf-8'))
    require(saved.get('format') == 1 and re.fullmatch(r'[0-9a-f]{32}', saved.get('owner',''))
            and re.fullmatch(r'[0-9a-f]{64}', saved.get('release','')), '安装记录格式异常。')
    digest = hashlib.sha256()
    for name in MANIFEST:
        path = RELEASE / name
        secure_path(path)
        digest.update(name.encode() + b'\0' + bytes.fromhex(sha256(path)))
    require(digest.hexdigest() == saved['release'], '安装发行文件指纹与注册记录不一致，已停止。')
    spec = importlib.util.spec_from_file_location('verified_paperdesk_bootstrap', RELEASE/'wizard/server/bootstrap.py')
    boot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(boot)
    state = boot.load_state()
    require(state == saved and list(boot.FILES) == MANIFEST, '安装标记或发行清单已变化。')
    boot.ensure_release(state, saved['release'])
    secure_path(CONFIG/'deploy.env')
    opts = state['options']
    env_text = ''.join("{}='{}'\n".format(k,v) for k,v in boot.env_values(opts,state['owner']).items())
    require((CONFIG/'deploy.env').read_text(encoding='utf-8') == env_text, 'Compose 环境配置与安装记录不一致。')
    return boot, state


def inventory(state):
    owner = state['owner'] if state else None
    found = {'containers':{}, 'networks':set(), 'volume':False, 'jobs':set()}
    items = {}
    for kind, listcmd, fmt in (
            ('container',['docker','ps','-a'],'{{.ID}} {{.Names}}'),
            ('network',['docker','network','ls'],'{{.ID}} {{.Name}}'),
            ('volume',['docker','volume','ls'],'{{.Name}} {{.Name}}')):
        tagged = set(command(listcmd + ['--filter','label=com.docker.compose.project='+PROJECT,
                                        '--format',fmt]).splitlines())
        all_names = command(listcmd + ['--format',fmt]).splitlines()
        reserved = {VOLUME,PROJECT+'_default',PROJECT+'_storage'} | {PROJECT+'-'+s+'-1' for s in SERVICES}
        for line in all_names:
            if line.split()[-1] in reserved:
                tagged.add(line)
        for line in tagged:
            identifier, name = line.split()
            require(owner, '发现同名 Docker 资源，但没有对应安装记录：' + name)
            info = json.loads(command(['docker',kind,'inspect',identifier]))[0]
            labels = (info['Config'] if kind == 'container' else info).get('Labels') or {}
            require(labels.get(LABEL) == owner and labels.get('com.docker.compose.project') == PROJECT,
                    'Docker 资源归属不符：' + name)
            if kind == 'container':
                service = labels.get('com.docker.compose.service')
                running = bool(info['State']['Running'])
                require(service in (*SERVICES,'excel','dump'), '出现未知服务：' + name)
                if name == PROJECT+'-'+service+'-1' and service in SERVICES:
                    mounts = info.get('Mounts', [])
                    if service == 'db':
                        require(any(x.get('Name')==VOLUME and x.get('Destination')=='/var/lib/postgresql/data'
                                    for x in mounts), '数据库未使用原有数据卷。')
                    found['containers'][service] = running
                else:
                    require(labels.get('com.docker.compose.oneoff','').lower()=='true'
                            and service in ('dump','excel'), '有其他一次性任务正在使用同一项目：'+name)
                    found['jobs'].add(info['Id'])
                items[info['Id']] = service
            elif kind == 'volume':
                require(name==VOLUME and labels.get('com.docker.compose.volume')=='pgdata','发现额外项目卷：'+name)
                found['volume'] = True
            else:
                suffix = name[len(PROJECT)+1:]
                require(name in (PROJECT+'_default',PROJECT+'_storage') and
                        labels.get('com.docker.compose.network')==suffix, '发现额外项目网络：'+name)
                found['networks'].add(name)
                for member in (info.get('Containers') or {}):
                    require(member in items, '网络有本项目之外的容器连接：'+name)
    if found['volume']:
        users=command(['docker','ps','-aq','--no-trunc','--filter','volume='+VOLUME]).splitlines()
        require(all(items.get(user)=='db' for user in users), '数据卷正在被项目数据库以外的容器使用。')
    if state and (CONFIG/'volume-created').exists():
        require(found['volume'],'登记的数据卷已缺失，不能继续。')
    return found


def inspect_units(state, journal):
    result = {}
    for name in (SERVICE,TIMER):
        props = command(['systemctl','show',name,'--property=LoadState,FragmentPath,ActiveState,UnitFileState,DropInPaths'],
                        accepted=(0,4))
        values = dict(line.split('=',1) for line in props.splitlines() if '=' in line)
        path = UNITS / name
        exists = os.path.lexists(path)
        fragment = values.get('FragmentPath','')
        require(not values.get('DropInPaths'), '同名系统任务存在附加配置，已停止：' + name)
        if exists:
            require(state is not None and (not fragment or fragment == str(path)), '同名系统任务归属不明：' + name)
            secure_path(path)
            require(path.read_bytes() == (RELEASE/'wizard/server'/name).read_bytes(), '系统任务与安装版本不符：' + name)
        elif fragment or values.get('LoadState','not-found') not in ('not-found',''):
            # If interrupted after unlink, systemd may still cache the just-removed verified unit.
            require(state and journal and journal['stage']=='removing' and fragment==str(path)
                    and values.get('ActiveState') in ('inactive','failed'), '同名系统任务来源无法确认：'+name)
        result[name] = dict(exists=exists, active=values.get('ActiveState','inactive'),
                            enabled=values.get('UnitFileState','disabled') in ('enabled','enabled-runtime'))
    return result


def generation():
    path=CONFIG/'operational'
    if not os.path.lexists(path):
        return None
    secure_path(path)
    st=path.stat()
    return [st.st_ino,st.st_mtime_ns,st.st_ctime_ns]


def load_journal(state):
    if not os.path.lexists(JOURNAL):
        return None
    secure_path(JOURNAL)
    j = json.loads(JOURNAL.read_text(encoding='utf-8'))
    require(j.get('owner') == state['owner'] and j.get('stage') in ('prepared','removing','retired','restored'),
            '下线进度记录格式异常。')
    return j


def no_runtime(resources, units):
    return not (resources['containers'] or resources['networks'] or resources['jobs']
                or any(item['exists'] for item in units.values()))


def status(state, resources, units, journal, gen):
    if not state:
        return 'absent'
    if journal and journal['generation'] == gen:
        if journal['stage']=='retired' and no_runtime(resources,units):
            return 'retired'
        if journal['stage'] in ('prepared','removing'):
            return 'pending'
    if gen is None or not resources['volume']:
        return 'incomplete'
    return 'installed'


def backup_target(boot,state):
    location=state['options']['backup']
    path=Path(location['path'])
    secure_path(CONFIG/'backup-location.json')
    require(json.loads((CONFIG/'backup-location.json').read_text(encoding='utf-8'))==location, '备份目录配置发生变化。')
    checked=boot.backup_location(str(path) if location['external'] else '-')
    require(checked==location, '备份挂载与初始配置不一致。')
    boot.validate_initial_backup(state,state['options'])
    require(path.is_dir() and path.resolve()==path, '备份根目录不可用。')
    token=path/'.paperdesk-wizard-owner'
    require(token.is_file() and token.resolve()==token and token.read_text().strip()==state['owner'],
            '备份目录缺少匹配的安装标记。')
    for folder in ('excel','postgres'):
        child=path/folder
        require(child.is_dir() and child.resolve()==child,'备份子目录无效：'+str(child))
        if location['external']:
            require(boot.backup_location(str(child))['device']==location['device'], '备份子目录挂载来源不符。')
    return path


def verify_artifacts(backup_root,ticket,day):
    require(TICKET.fullmatch(ticket), '备份回执标识无效。')
    try:
        valid_day=datetime.strptime(day,'%Y-%m-%d').strftime('%Y-%m-%d')==day
    except ValueError:
        valid_day=False
    require(valid_day, '备份日期格式错误。')
    root=Path(backup_root)
    excel=root/'excel'/ticket/('论文登记台_'+day+'.xlsx')
    archives=list((root/'postgres'/ticket).glob('registry-*/registry.dump'))
    require(len(archives)==1, '本次完整数据库归档数量异常。')
    dump=archives[0]
    manifest=dump.with_suffix('.dump.sha256')
    for path in (excel,dump,manifest):
        require(path.is_file() and path.resolve()==path and path.stat().st_size>0, '归档不存在或路径被重定向：'+str(path))
    expected=manifest.read_text(encoding='ascii')
    match=re.fullmatch(r'([0-9a-f]{64})  registry\.dump\n?',expected)
    require(match and sha256(dump)==match.group(1), '本次完整数据库备份 SHA-256 核验失败。')
    with dump.open('rb') as stream:
        require(stream.read(5)==b'PGDMP','数据库备份不是 PostgreSQL 自定义归档。')
    try:
        with ZipFile(excel) as book:
            require(book.comment==('PaperRegistry/postgres-daily-xlsx/1/'+day).encode('ascii')
                    and 'xl/workbook.xml' in book.namelist() and book.testzip() is None,'本次 Excel 备份完整性核验失败。')
    except BadZipFile as exc:
        raise RuntimeError('本次 Excel 备份文件损坏。') from exc
    return {'dump':str(dump),'excel':str(excel),'sha256':match.group(1)}


@contextlib.contextmanager
def locked(path, *, wait=False):
    import fcntl
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd,'r+') as handle:
        st=os.fstat(handle.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid==0 and not st.st_mode & 0o022,
                '锁文件归属异常：'+str(path))
        try:
            fcntl.flock(handle.fileno(),fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise RuntimeError('已有向导部署或维护任务，请在它结束后重试。') from exc
        yield


def save(boot, journal):
    boot.record(JOURNAL,journal)
    descriptor=os.open(str(CONFIG),os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def wait_scheduled(state, journal):
    notified=False
    while True:
        units=inspect_units(state,journal)
        if units[SERVICE]['active'] in ('inactive','failed'):
            return
        if not notified:
            log('正在等待已有的备份任务结束。')
            notified=True
        time.sleep(2)


def final_backup(boot,state,cmd,root):
    now=datetime.now(timezone.utc)
    day=now.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    ticket='retire-'+now.strftime('%Y%m%dT%H%M%SZ')+'-'+secrets.token_hex(6)
    for child in ('excel','postgres'):
        require(not os.path.lexists(root/child/ticket), '本次备份目录已存在，请重试。')
    command(cmd+['run','--rm','--no-deps','-T','excel','python','excel_job.py',
                 '--directory','/backups/excel/'+ticket,'--date',day],capture=False)
    command(cmd+['run','--rm','--no-deps','-T','-e','PG_BACKUP_DIR=/backups/postgres/'+ticket,'dump'],capture=False)
    require(backup_target(boot,state)==root,'备份存储位置在备份中发生变化。')
    return ticket,day,verify_artifacts(root,ticket,day)


def restore_availability(boot,state,cmd,journal):
    # Reopen only the services and timer that were active at the start of this attempt.
    before=journal['before']
    current=inventory(state)
    for service in ('db','app','edge'):
        if before['running'].get(service) and not current['containers'].get(service):
            command(cmd+['start',service],capture=False)
    if not before['running'].get('db') and current['containers'].get('db'):
        command(cmd+['stop','db'],capture=False)
    if before['timer_active']:
        command(['systemctl','start',TIMER],capture=False)
    if before['running'].get('edge') and before['running'].get('app') and before['running'].get('db'):
        boot.probe_gateway(state['options'])
    journal['stage']='restored'
    save(boot,journal)
    log('已恢复本次操作前运行的服务和备份计时器状态。')


def clean_runtime(boot,state,cmd,journal):
    # Validate ownership again immediately before Compose removes any project resources.
    current=inventory(state)
    require(not current['jobs'] and not any(current['containers'].get(name) for name in ('app','edge')),
            '有运行中的写入服务或备份任务，下线已暂停。')
    if current['containers'] or current['networks']:
        command(cmd+['down'],capture=False)
    left=inventory(state)
    require(not (left['containers'] or left['networks'] or left['jobs']) and left['volume'],
            '尚有运行资源或原始数据卷无法确认。')
    units=inspect_units(state,journal)
    require(all(item['active'] in ('inactive','failed') for item in units.values()), '备份服务未停止。')
    if units[TIMER]['exists']:
        command(['systemctl','disable',TIMER],capture=False)
    for name in (TIMER,SERVICE):
        if inspect_units(state,journal)[name]['exists']:
            (UNITS/name).unlink()
    command(['systemctl','daemon-reload'],capture=False)
    require(no_runtime(inventory(state),inspect_units(state,journal)),'尚有未卸载的服务或定时任务。')
    journal['stage']='retired'
    save(boot,journal)


def retire(boot,state,resources,units,journal,gen,mode):
    root=backup_target(boot,state)
    cmd=boot.compose_cmd(state['options'])
    command(cmd+['config','--quiet'])
    if mode!='pending':
        journal={'format':1,'owner':state['owner'],'generation':gen,'stage':'prepared',
                 'before':{'running':resources['containers'],
                           'timer_active':units[TIMER]['active'] in ('active','activating','reloading')}}
        save(boot,journal)
    # A crash after verified archival and runtime removal needs only systemd cleanup.
    if (journal['stage']=='removing' and not resources['containers'] and not resources['jobs']):
        verified=verify_artifacts(root,journal['ticket'],journal['day'])
        require(verified==journal['artifacts'], '上次下线的归档与回执不一致。')
        with locked(CONFIG/'backup.lock',wait=True):
            clean_runtime(boot,state,cmd,journal)
        return journal
    # If the operator restarted services after an interruption, always capture fresh records.
    journal['stage']='prepared'
    save(boot,journal)
    try:
        if units[TIMER]['exists'] and units[TIMER]['active'] not in ('inactive','failed'):
            command(['systemctl','stop',TIMER],capture=False)
        wait_scheduled(state,journal)
        with locked(CONFIG/'backup.lock',wait=True):
            current=inventory(state)
            require(not current['jobs'], '检测到独立运行的数据库或 Excel 任务，请等待完成后重试。')
            require(current['volume'], '原数据库卷缺失。')
            for service in ('edge','app'):
                if current['containers'].get(service):
                    command(cmd+['stop',service],capture=False)
            if not current['containers'].get('db'):
                # Only the private database can start here, with its pre-existing labeled volume.
                command(cmd+['up','-d','--no-recreate','--no-build','db'],capture=False)
            boot.wait_database(cmd)
            log('已暂停网页写入，正在创建本次专用 Excel 和含附件的数据库归档。')
            ticket,day,artifacts=final_backup(boot,state,cmd,root)
            committed=dict(journal,ticket=ticket,day=day,artifacts=artifacts,stage='removing')
            save(boot,committed)
            journal.update(committed)
            log('两份归档均已核验。正在卸载运行服务，保留数据库卷和安装目录。')
            clean_runtime(boot,state,cmd,journal)
    except BaseException:
        if journal['stage']=='prepared':
            log('最终备份未完成，正在恢复操作开始时的运行状态。')
            try:
                restore_availability(boot,state,cmd,journal)
            except BaseException as failure:
                log('自动恢复未完成，请检查服务状态后重试：'+str(failure))
        else:
            log('归档已经验证，下线清理仍可重试。')
        raise
    return journal


def report(journal):
    artifacts=journal['artifacts']
    log('完整数据库（含附件）：'+artifacts['dump'])
    log('Excel：'+artifacts['excel'])
    log('数据库卷：'+VOLUME+'；配置、凭据和发行文件：'+str(ROOT))


def absent():
    # Do not create a lock, directories, containers or unit files on an unrelated, unused host.
    if shutil.which('docker',path=environment()['PATH']):
        inventory(None)
    for name in (SERVICE,TIMER):
        require(not os.path.lexists(UNITS/name), '有同名 systemd 单元，但没有向导安装记录。')
    if shutil.which('systemctl',path=environment()['PATH']):
        inspect_units(None,None)
    log('PAPERDESK_RETIRE_STATE=absent')
    log('未发现此向导的安装，无需下线。')


def execute(action):
    require(sys.platform.startswith('linux') and os.geteuid()==0,'请在 Linux 服务器上使用 root 或 sudo -n 运行。')
    require(sys.version_info>=(3,8),'需要服务器 Python 3.8 或以上版本。')
    require(not (os.path.lexists(INSTALL_ROOT) and (LEGACY_ROOT / 'config/install.json').is_file()),
            '新旧安装目录同时存在，请先核对站点归属，再执行卸载。')
    if not os.path.lexists(ROOT):
        absent()
    else:
        log('目标安装目录：' + str(ROOT))
        secure_path(ROOT,regular=False)
        with locked(LOCK):
            boot,state=trusted_install()
            journal=load_journal(state)
            gen=generation()
            resources=inventory(state)
            units=inspect_units(state,journal)
            mode=status(state,resources,units,journal,gen)
            log('PAPERDESK_RETIRE_STATE='+mode)
            if mode=='incomplete' and no_runtime(resources,units):
                log('首次部署尚未完成，已确认没有容器、网络或定时任务。现有数据卷和安装目录保留，无需清理。')
                log('PAPERDESK_RETIRE_CHECK_OK' if action=='check' else 'PAPERDESK_RETIRE_OK')
                return
            if mode=='incomplete':
                raise RuntimeError('原安装未完成或无法确认数据卷，未下线。请先用原配置完成或修复安装。')
            require(not os.path.lexists(CONFIG/'pending-https.json'),'有未完成的 HTTPS 配置，请先按原配置重试部署。')
            if mode=='retired':
                log('本次部署已完成下线，数据卷和配置仍保留。')
                report(journal)
            else:
                backup_target(boot,state)
                if action=='remove':
                    receipt=retire(boot,state,resources,units,journal,gen,mode)
                    report(receipt)
                else:
                    log('归属和备份目的地已核对。卸载时会先创建新的完整数据库与 Excel 备份。')
    log('PAPERDESK_RETIRE_CHECK_OK' if action=='check' else 'PAPERDESK_RETIRE_OK')


def main(argv):
    if len(argv)!=1 or argv[0] not in ('check','remove'):
        print('用法：retire.py check|remove',file=sys.stderr)
        return 2
    try:
        execute(argv[0])
    except KeyboardInterrupt:
        print('已中断。可以使用相同配置重新检查和下线。',file=sys.stderr)
        return 130
    except Exception as error:
        print('下线未完成：'+str(error),file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main(sys.argv[1:]))
