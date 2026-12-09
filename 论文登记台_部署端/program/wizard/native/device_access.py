#!/usr/bin/env python3
"""Fixed-destination SSH for PaperDesk members. Issuance and revocation require site root."""
import base64
import binascii
import contextlib
import fcntl
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import select
import shutil
import socket
import ssl
import stat
import struct
import subprocess
import sys
import tempfile
import time

SITE = Path('/home/Paper_Registration')
HOME = SITE / 'device-access'
USER = 'paperdesk-view'
NATIVE = 'paperdesk-native'
PROGRAM = HOME / 'device_access.py'
SHELL = HOME / 'device-shell'
OWNER = HOME / 'owner.json'
ROUTE = HOME / 'route.json'
KEYS = HOME / '.ssh/authorized_keys'
ISSUER = HOME / 'member-issuer'
MEMBER_KEY = ISSUER / 'member.key'
INSTALL_LOCK = Path('/run/paperdesk-native-install.lock')
DEVICE_LOCK = Path('/run/paperdesk-native-device.lock')
ENV = {'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
       'LC_ALL': 'C', 'HOME': '/root'}
HOST_TYPES = {'ssh-ed25519', 'ssh-rsa', 'ecdsa-sha2-nistp256', 'ecdsa-sha2-nistp384',
              'ecdsa-sha2-nistp521'}


def need(condition, message):
    if not condition:
        raise ValueError(message)


def secure(path, directory=False):
    for element in [*reversed(path.parents), path]:
        info = element.lstat()
        is_dir = element != path or directory
        need((stat.S_ISDIR if is_dir else stat.S_ISREG)(info.st_mode) and info.st_uid == 0
             and not info.st_mode & 0o022, '运维路径类型、归属或权限异常：' + str(element))


def atomic(path, content, mode=0o644):
    secure(path.parent, True)
    if os.path.lexists(path):
        secure(path)
        if path.read_bytes() == content and stat.S_IMODE(path.stat().st_mode) == mode:
            return
    handle, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(handle, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def json_file(path):
    secure(path)
    return json.loads(path.read_bytes())


def write_json(path, data):
    atomic(path, (json.dumps(data, sort_keys=True)+'\n').encode())


def call(args):
    result = subprocess.run([str(a) for a in args], env=ENV, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=20)
    need(result.returncode == 0, str(args[0])+' 失败：'
         +result.stderr.decode('utf8','replace').strip()[:400])
    return result.stdout.decode('utf8').strip()


def shell_body():
    python = str(Path(sys.executable).resolve())
    need(re.fullmatch(r'/[A-Za-z0-9/_.-]+',python), 'Python 的路径不能用于设备专用 shell。')
    secure(Path(python))
    return ('#!/bin/sh\nexec '+python+' -I -B '+str(PROGRAM)+' login "$@"\n').encode()


def public_key(line, device=False):
    words = line.split()
    need(2 <= len(words) and len(line) <= 8192 and '\n' not in line and '\r' not in line,
         '请提供单行 SSH 公钥。')
    kind, blob = words[:2]
    need(kind in ({'ssh-ed25519'} if device else HOST_TYPES), '不支持的 SSH 公钥类型。')
    try:
        raw = base64.b64decode(blob, validate=True)
        n = struct.unpack('>I',raw[:4])[0]
        need(raw[4:4+n] == kind.encode('ascii') and len(raw) > n+8, '公钥类型或内部长度错误。')
        if kind == 'ssh-ed25519':
            need(raw[n+4:n+8] == b'\0\0\0\x20' and len(raw) == n+40, 'ED25519 公钥格式错误。')
    except (ValueError, struct.error, binascii.Error) as error:
        raise ValueError('无效 SSH 公钥。') from error
    return kind+' '+base64.b64encode(raw).decode('ascii'), hashlib.sha256(raw).hexdigest()


def ssh_config(for_account=False):
    daemon = shutil.which('sshd', path=ENV['PATH'])
    need(daemon, '缺少运行 OpenSSH 服务器的 sshd。')
    args = [daemon,'-T']
    if for_account:
        parts = os.environ.get('SSH_CONNECTION','').split()
        peer = parts[0] if len(parts)==4 else '127.0.0.1'
        import ipaddress
        peer = str(ipaddress.ip_address(peer))
        args += ['-C','user='+USER+',host='+peer+',addr='+peer]
    values = {}
    for line in call(args).splitlines():
        name, _, value = line.partition(' ')
        values.setdefault(name,[]).append(value.strip())
    return values


def host_keys():
    registered = set()
    for name in ssh_config().get('hostkey',[]):
        path = Path(name)
        if not path.is_absolute() or not path.exists():
            continue
        secure(path)
        line = call(['ssh-keygen','-y','-f',path])
        if line.split(' ',1)[0] not in HOST_TYPES:
            continue
        pub, _ = public_key(line)
        registered.add(pub)
    need(registered, 'sshd 未提供可核实的主机公钥。')
    return sorted(registered)


def check_policy():
    cfg = ssh_config(True)
    items = lambda name: cfg.get(name,[''])[0].lower().split()
    need(items('pubkeyauthentication') == ['yes'], 'sshd 未允许该账号使用公钥。')
    for option in ('authorizedkeyscommand','trustedusercakeys','forcecommand'):
        need(items(option) == ['none'], 'sshd 已为此账号配置 '+option+'；请管理员核对专用设备账号策略。')
    need(items('permituserenvironment') == ['no'], '专用设备账号须禁用用户环境文件。')
    need(items('permittunnel') == ['no'], '专用设备账号须禁用 SSH 网络隧道设备。')
    methods = items('authenticationmethods')
    hint = '请管理员核对专用账号 paperdesk-view 的 SSH 公钥认证策略。'
    need('publickey' in methods or methods==['any'], '此账号的认证组合不支持仅用设备公钥。'+hint)
    requires_key = all('publickey' in option.split(',') for option in methods)
    if not requires_key and items('disableforwarding') != ['yes']:
        for option in ('hostbasedauthentication','gssapiauthentication','kerberosauthentication'):
            need(items(option) in (['no'],['']), '此账号可通过额外的 '+option+' 认证。'+hint)
    files = cfg.get('authorizedkeysfile',[''])[0].split()
    permitted = {'.ssh/authorized_keys','%h/.ssh/authorized_keys',str(KEYS)}
    allowed = permitted | {v+'2' for v in permitted}
    need(any(x in permitted for x in files) and all(x in allowed for x in files),
         '该账号的 AuthorizedKeysFile 不包含受本工具管理的标准路径，或另有不受管的密钥路径。')
    need(not os.path.lexists(KEYS.with_name('authorized_keys2')), '存在另一份 SSH 授权文件。')
    return cfg


def site_state(active=True):
    state = json_file(SITE/'config/install.json')
    need(state.get('format') == 'paperdesk-native-v1' and state.get('access') == 'employee-v1'
         and re.fullmatch('[0-9a-f]{32}',state.get('owner','')), '站点安装记录不匹配。')
    if active:
        secure(SITE/'config/operational')
        live = json_file(SITE/'config/site.json')
        port = state['options']['team_port']
        need(type(port) is int and (port==443 or 1024<=port<=65535) and live.get('team_port')==port,
             '团队端口与已安装站点不一致。')
        cert = SITE/'config/runtime/team/tls.crt'
        secure(cert)
        cert_pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text('ascii'))).hexdigest()
        need(state.get('team_pin') == cert_pin, '团队站点的 TLS 指纹与安装记录不一致。')
        service_user = pwd.getpwnam(NATIVE)
        need(service_user.pw_uid > 0 and service_user.pw_uid == state['identity'][0], '站点服务账号不匹配。')
        state['route'] = {'owner':state['owner'],'port':port,'pin':cert_pin,'uid':service_user.pw_uid}
    return state


def account():
    try:
        return pwd.getpwnam(USER)
    except KeyError:
        return None


def exact_account(marker):
    user = account()
    group = grp.getgrnam(USER)
    need(user and user.pw_uid > 0 and group.gr_gid>0 and user.pw_gid == group.gr_gid
         and not group.gr_mem and user.pw_dir == str(HOME) and user.pw_shell == str(SHELL)
         and user.pw_gecos == 'PaperDesk device '+marker['owner']
         and set(os.getgrouplist(USER,group.gr_gid)) == {group.gr_gid}, '拒绝使用不属于本站的账号或组。')
    need(marker.get('identity') in (None,[user.pw_uid,group.gr_gid]), '设备账号的 UID/GID 已变化。')
    # '*' is an impossible password hash without the Linux shadow locked-prefix '!' that can deny pubkeys.
    shadow = call(['getent','shadow',USER]).split(':')
    need(len(shadow)>=2 and shadow[0] == USER and shadow[1] == '*', '设备账号的密码状态异常。')
    return [user.pw_uid,group.gr_gid]


def prepare(state):
    # Evaluate before allocating the principal and again with its actual primary group.
    check_policy()
    if not os.path.lexists(HOME):
        try:
            grp.getgrnam(USER)
        except KeyError:
            pass
        else:
            raise ValueError('存在同名组，拒绝接管。')
        need(not account(), '存在同名用户，拒绝接管。')
        secure(HOME.parent, True)
        with tempfile.TemporaryDirectory(prefix='.paperdesk-device-',dir=HOME.parent) as stage_name:
            stage = Path(stage_name)
            staged_home = stage/'new'
            staged_home.mkdir(mode=0o755)
            staged_home.chmod(0o755)
            write_json(staged_home/'owner.json', {'owner':state['owner'], 'format':1,'identity':None})
            staged_home.rename(HOME)
    marker = json_file(OWNER)
    need(marker.get('format')==1 and marker.get('owner')==state['owner'], '设备目录不属于此站点。')
    for path in (HOME, HOME/'.ssh'):
        if not os.path.lexists(path):
            path.mkdir(mode=0o755)
            path.chmod(0o755)
        secure(path, True)
    atomic(PROGRAM, Path(__file__).read_bytes())
    atomic(SHELL, shell_body(), 0o755)
    if account() is None:
        need(marker.get('identity') is None, '原设备账号缺失，请恢复原身份。')
        try:
            grp.getgrnam(USER)
        except KeyError:
            pass
        else:
            raise ValueError('同名组已存在，拒绝接管。')
        call(['useradd','--system','--user-group','--no-create-home','--home-dir',HOME,
              '--shell',SHELL,'--password','*','--expiredate','1970-01-02','--comment','PaperDesk device '+state['owner'],USER])
    identity = exact_account(marker)
    check_policy()
    if marker.get('identity') is None:
        call(['usermod','--expiredate','',USER])
        write_json(OWNER,dict(marker,identity=identity))


def device_line(key, digest):
    return 'restrict,command="paperdesk-device '+digest+'" '+key


def read_keys():
    if not os.path.lexists(KEYS):
        return {}
    secure(KEYS)
    result = {}
    for line in KEYS.read_text('ascii').splitlines():
        prefix = re.fullmatch(r'restrict,command="paperdesk-device ([0-9a-f]{64})" (ssh-ed25519 [A-Za-z0-9+/=]+)',line)
        need(prefix, '设备授权文件含未知或被修改的记录。')
        key, digest = public_key(prefix[2],device=True)
        need(prefix[1]==digest and key==prefix[2] and digest not in result, '设备公钥记录不一致。')
        result[digest] = key
    return result


def save_keys(keys):
    atomic(KEYS,''.join(device_line(key,d)+'\n' for d,key in sorted(keys.items())).encode())


def match_owner(state):
    marker = json_file(OWNER)
    need(marker.get('format')==1 and marker.get('owner')==state['owner'], '设备目录不属于本站。')
    return marker


def update_route(state):
    match_owner(state)
    write_json(ROUTE,state['route'])


def peer_owned(sock, route):
    # Check this *established* loopback connection, not merely the port number of a listener.
    # A legacy site can be moved/retired without running this release's hooks.
    import ipaddress
    def local(text):
        addr, raw_port = text.split(':')
        packed = b''.join(struct.pack('=I',int(addr[i:i+8],16)) for i in range(0,len(addr),8))
        ip = ipaddress.ip_address(packed)
        ip = getattr(ip,'ipv4_mapped',None) or ip
        return str(ip),int(raw_port,16)
    peer, own = sock.getpeername()[:2],sock.getsockname()[:2]
    end = time.monotonic()+2
    while True:
        for table in ('/proc/net/tcp','/proc/net/tcp6'):
            try:
                with open(table,encoding='ascii') as stream:
                    next(stream,None)
                    for line in stream:
                        f = line.split()
                        if len(f) >= 10 and f[3]=='01' and local(f[1])==peer and local(f[2])==own:
                            if int(f[7])==route['uid'] and int(f[9])!=0:
                                return
                            if int(f[9])!=0:
                                raise ValueError('团队端口已由其他系统账号占用。')
            except FileNotFoundError:
                continue
        need(time.monotonic()<end, '无法核验本次连接归属登记台服务账号。')
        time.sleep(.04)


def check_target(route):
    port, pin = route['port'],route['pin']
    need(type(port) is int and (port == 443 or 1024 <= port <= 65535) and
         re.fullmatch('[0-9a-f]{64}',pin) and type(route['uid']) is int and route['uid']>0,
         '设备站点路由无效。')
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    # The private CA-independent identity is the leaf DER hash enrolled by root.
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    destination = ('127.0.0.1',port)
    with socket.create_connection(destination,timeout=5) as raw, ctx.wrap_socket(raw) as verified:
        need(hashlib.sha256(verified.getpeercert(binary_form=True)).hexdigest() == pin,
             '站点证书指纹已变化；请管理员重新批准设备或刷新路由。')
    stream = socket.create_connection(destination, timeout=5)
    try:
        peer_owned(stream,route)
        return stream
    except BaseException:
        stream.close()
        raise


def permission_stamp():
    return tuple((s.st_ino,s.st_mtime_ns,s.st_size) for s in (ROUTE.stat(),KEYS.stat()))


def pump(sock,digest,route,stamp):
    # Bounded, nonblocking full-duplex flow; recheck revocation even on idle/blocked channels.
    os.set_blocking(0,False)
    os.set_blocking(1,False)
    sock.setblocking(False)
    incoming, outgoing = bytearray(),bytearray()
    eof_in = eof_net = write_closed = False
    until_check = time.monotonic()
    while True:
        now = time.monotonic()
        if now >= until_check:
            current = permission_stamp()
            if current != stamp:
                need(digest in read_keys() and json_file(ROUTE)==route,'此设备已撤销或站点路由已更新。')
                stamp = current
            until_check = now+1
        if eof_in and not outgoing and not write_closed:
            sock.shutdown(socket.SHUT_WR)
            write_closed = True
        if eof_net and not incoming:
            return
        readers = ([0] if not eof_in and len(outgoing)<131072 else [])+([sock] if not eof_net and len(incoming)<131072 else [])
        writers = ([1] if incoming else [])+([sock] if outgoing else [])
        ready,writable,_ = select.select(readers,writers,[],max(0,until_check-time.monotonic()))
        if 0 in ready:
            block = os.read(0,65536)
            outgoing.extend(block)
            eof_in = not block
        if sock in ready:
            block = sock.recv(65536)
            incoming.extend(block)
            eof_net = not block
        if 1 in writable:
            del incoming[:os.write(1,incoming)]
        if sock in writable:
            del outgoing[:sock.send(outgoing)]


def login(args):
    need(len(args)==2 and args[0]=='-c' and os.environ.get('SSH_ORIGINAL_COMMAND')=='paperdesk-web',
         '该账号仅供已授权登记台客户端使用。')
    match = re.fullmatch('paperdesk-device ([0-9a-f]{64})',args[1])
    need(match and os.geteuid()!=0 and pwd.getpwuid(os.geteuid()).pw_name==USER, '此 SSH 命令未获授权。')
    stamp = permission_stamp()
    need(match[1] in read_keys(),'此设备尚未授权或已撤销。')
    route = json_file(ROUTE)
    with check_target(route) as sock:
        os.write(1,b'PAPERDESK_DEVICE_READY\n')
        pump(sock,match[1],route,stamp)


def issuer_exists():
    if not os.path.lexists(ISSUER):
        return False
    secure(ISSUER, directory=True)
    need(stat.S_IMODE(ISSUER.stat().st_mode) == 0o700, '成员签发目录须归 root 且权限为 0700。')
    return True


def member_key_exists():
    if not issuer_exists() or not os.path.lexists(MEMBER_KEY):
        return False
    secure(MEMBER_KEY)
    info = MEMBER_KEY.stat()
    need(stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1 and 0 < info.st_size <= 8192,
         '成员签发密钥须为 root 独占的 0600 常规文件。')
    return True


def generate_member_key():
    if not issuer_exists():
        ISSUER.mkdir(mode=0o700)
    # Generate under the restricted directory. Publish only the complete private file atomically.
    with tempfile.TemporaryDirectory(dir=ISSUER) as staging:
        path = Path(staging) / 'member'
        call(['ssh-keygen','-q','-t','ed25519','-N','','-C','paperdesk-member','-f',str(path)])
        secure(path)
        need(public_key(call(['ssh-keygen','-y','-P','','-f',str(path)]), device=True)[0]
             == public_key(Path(str(path)+'.pub').read_text('ascii').strip(), device=True)[0],
             '新成员密钥公私部分不匹配。')
        atomic(MEMBER_KEY,path.read_bytes(),0o600)


def current_member(create=False):
    if not member_key_exists():
        if not create:
            return {}
        generate_member_key()
        need(member_key_exists(), '新成员密钥未完整生成。')
    key,digest = public_key(call(['ssh-keygen','-y','-P','','-f',str(MEMBER_KEY)]), device=True)
    return {digest:key}


def revoke_members():
    # Remove our canonical copy first: after interruption an old key cannot be re-issued.
    # Existing channels check authorized_keys at least once per second.
    if member_key_exists():
        MEMBER_KEY.unlink()
    save_keys({})


def member_check():
    for executable in ('ssh-keygen','sshd','useradd','usermod','getent'):
        need(shutil.which(executable, path=ENV['PATH']), '缺少专用 SSH 账号所需的程序：'+executable)
    check_policy()
    host_keys()
    if os.path.lexists(HOME):
        state = site_state(active=False)
        marker = match_owner(state)
        if marker.get('identity') is not None or account() is not None:
            exact_account(marker)
        read_keys()
        member_key_exists()
    else:
        need(not account(), '存在同名用户，拒绝接管。')
        try:
            grp.getgrnam(USER)
        except KeyError:
            pass
        else:
            raise ValueError('存在同名组，拒绝接管。')


def configure_members(state, action):
    need(state['options'].get('ssh_only') is True,
         '本站尚未升级到成员 SSH 版，请先运行一键部署。')
    with check_target(state['route']):
        pass
    prepare(state)
    # Validate the managed key file before switching from legacy per-device authorization.
    read_keys()
    member = current_member(create=action=='issue')
    update_route(state)
    save_keys(member)
    if action=='issue':
        host_records = host_keys()
        private = base64.b64encode(MEMBER_KEY.read_bytes()).decode('ascii')
        public = next(iter(member.values()))
        # This machine-readable response is exclusively for the admin's authenticated SSH channel.
        print('PAPERDESK_MEMBER_PRIVATE_V1='+private)
        print('PAPERDESK_MEMBER_PUBLIC_V1='+public)
        for key in host_records:
            print('PAPERDESK_HOST_KEY='+key)
        print('PAPERDESK_MEMBER_ISSUE_OK')
    else:
        print('PAPERDESK_MEMBER_PREPARE_OK')


@contextlib.contextmanager
def locked(path, operation):
    with os.fdopen(os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600),'r+') as held:
        fcntl.flock(held.fileno(),operation)
        yield


def admin(action):
    need(sys.platform.startswith('linux') and os.geteuid()==0,'成员 SSH 管理需要 Linux 管理员权限。')
    os.umask(0o077)
    if action=='member-check':
        member_check()
        print('PAPERDESK_MEMBER_CHECK_OK')
        return
    need(action in ('member-prepare','issue','revoke-members','disable'), '未知成员管理操作。')
    # The installer/retirer already holds the outer lock for prepare/disable.
    site_lock = locked(INSTALL_LOCK,fcntl.LOCK_SH) if action in ('issue','revoke-members') else contextlib.nullcontext()
    with site_lock, locked(DEVICE_LOCK,fcntl.LOCK_EX):
        state = site_state(active=action in ('member-prepare','issue'))
        if action in ('member-prepare','issue'):
            configure_members(state,action)
        elif os.path.lexists(HOME):
            match_owner(state)
            revoke_members()
            if action=='disable' and os.path.lexists(ROUTE):
                secure(ROUTE)
                ROUTE.unlink()
            print('PAPERDESK_MEMBER_REVOKED')
        else:
            print('PAPERDESK_MEMBER_REVOKED')


def main(args):
    if args[:1]==['login']:
        login(args[1:])
    else:
        need(len(args)==1,'用法：device_access.py issue|revoke-members|member-check|member-prepare|disable')
        admin(args[0])


if __name__=='__main__':
    try:
        main(sys.argv[1:])
    except (ValueError, RuntimeError, KeyError, OSError, subprocess.SubprocessError) as error:
        sys.exit('登记台设备访问失败：'+str(error))
