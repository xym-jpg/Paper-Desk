"""Authenticated, read-only publication of completed backup snapshots over team TLS."""
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

PREFIX = '/_paperdesk_backup/'
DAY = r'[0-9]{4}-[0-9]{2}-[0-9]{2}'
TICKET = r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{10}'
GROUPS = {'daily': DAY, 'retire': TICKET, 'deploy': TICKET}
LIMIT = 200


def bounded(path, size=32768):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or not 0 < info.st_size <= size:
        raise ValueError('归档元数据异常')
    return path.read_bytes()


def folder_ok(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022 or path.resolve() != path:
        raise ValueError('归档目录异常')


def archive_root(config):
    path = Path(config['path'])
    if not path.is_absolute():
        raise ValueError('归档路径异常')
    folder_ok(path)
    device = config['device']
    if device is not None:
        info = subprocess.run(['findmnt','--json','--output','TARGET,SOURCE','--target',str(path)],
                              check=True,text=True,stdout=subprocess.PIPE,timeout=5)
        mounts = json.loads(info.stdout)['filesystems']
        if len(mounts) != 1 or {k:mounts[0][k] for k in ('source','target')} != device:
            raise ValueError('备份挂载未就绪')
    if bounded(path/'.paperdesk-native-owner',80).decode('ascii').strip() != config['owner']:
        raise ValueError('备份归属异常')
    return path


def index(path, after):
    keys=[]
    for group, pattern in sorted(GROUPS.items()):
        sub = path/group
        if not os.path.lexists(sub):
            continue
        folder_ok(sub)
        for entry in sub.iterdir():
            key = group+'/'+entry.name
            if key > after and re.fullmatch(pattern, entry.name):
                folder_ok(entry)
                keys.append(key)
    keys.sort()
    return {'items':keys[:LIMIT], 'next':keys[LIMIT-1] if len(keys)>LIMIT else ''}


def unpack_manifest(base, group, ticket, owner):
    folder_ok(base/group)
    folder = base/group/ticket
    folder_ok(folder)
    data = bounded(folder/'manifest.json')
    item = json.loads(data)
    day = item['day']
    if not re.fullmatch(DAY,day) or group=='daily' and day!=ticket:
        raise ValueError('归档日期异常')
    filenames = {'sqlite':'papers.sqlite3','excel':'论文登记台_'+day+'.xlsx'}
    sums = item['sha256']
    if (item.get('format') != 'paperdesk-native-v1' or item.get('owner') != owner or
            set(sums)!=set(filenames.values()) or not all(re.fullmatch('[0-9a-f]{64}', v) for v in sums.values())):
        raise ValueError('归档清单异常')
    return folder, data, filenames


def send_archive(handler, file):
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid!=0 or info.st_mode & 0o022:
        raise ValueError('归档文件权限异常')
    with file.open('rb') as stream:
        handler.send_response(200)
        handler.send_header('Content-Type','application/octet-stream')
        handler.send_header('Content-Length',str(os.fstat(stream.fileno()).st_size))
        handler.send_header('Cache-Control','no-store')
        handler.send_header('X-Content-Type-Options','nosniff')
        handler.end_headers()
        try:
            shutil.copyfileobj(stream,handler.wfile,128*1024)
        except (TimeoutError,ConnectionError):
            handler.close_connection=True


def dispatch(handler, root):
    if not handler.path.startswith(PREFIX):
        return False
    try:
        if handler.command != 'GET':
            handler.send(405,{'error':'只支持备份下载。'})
            return True
        config = json.loads(bounded(Path(root)/'config/backup-sync.json'))
        token = config['token']
        auth = handler.headers.get_all('Authorization',[])
        if not isinstance(token,str) or not re.fullmatch('[0-9a-f]{64}',token):
            raise ValueError('未设置备份读取凭据')
        if (len(auth)!=1 or len(auth[0])!=71 or not auth[0].isascii()
                or not hmac.compare_digest(auth[0], 'Bearer '+token)):
            handler.send(403,{'error':'需要管理员备份凭据。'})
            return True
        base = archive_root(config)
        route = handler.path[len(PREFIX):]
        if route=='index' or route.startswith('index?after='):
            after = route[12:] if route!='index' else ''
            if after:
                parts=after.split('/')
                if len(parts)!=2 or parts[0] not in GROUPS or not re.fullmatch(GROUPS[parts[0]],parts[1]):
                    handler.send(400,{'error':'分页标识异常。'})
                    return True
            handler.send(200,dict(owner=config['owner'],version=1,**index(base,after)))
            return True
        parts=route.split('/')
        if len(parts)!=3 or parts[0] not in GROUPS or not re.fullmatch(GROUPS[parts[0]],parts[1]) or parts[2] not in ('manifest','sqlite','excel'):
            handler.send(404,{'error':'归档不存在。'})
            return True
        folder, data, names = unpack_manifest(base,parts[0],parts[1],config['owner'])
        if parts[2]=='manifest':
            handler.send(200,data)
        else:
            send_archive(handler,folder/names[parts[2]])
    except FileNotFoundError:
        handler.send(404,{'error':'归档或备份配置尚未就绪。'})
    except (ValueError,KeyError,TypeError,OSError,subprocess.SubprocessError):
        handler.send(503,{'error':'备份暂不可用，请检查服务器归档和挂载状态。'})
    return True
