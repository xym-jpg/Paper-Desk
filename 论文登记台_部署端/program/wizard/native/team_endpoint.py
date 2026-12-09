"""Site-specific TLS identity for the portable Windows client and backup reader."""
import hashlib
import os
from pathlib import Path
import shutil
import ssl
import stat
import subprocess
import tempfile


OPENSSL_PATH = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
OPENSSL_CONFIG = """[req]
prompt = no
distinguished_name = name
x509_extensions = endpoint
[name]
CN = paperdesk-team
[endpoint]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:paperdesk-team
"""


def openssl(args, *, check=True):
    binary = shutil.which('openssl', path=OPENSSL_PATH)
    if not binary:
        raise RuntimeError('生成或检查团队 TLS 证书需要服务器的 openssl。')
    result = subprocess.run([binary, *map(str, args)], env={'PATH': OPENSSL_PATH, 'LC_ALL': 'C'},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and result.returncode:
        message = result.stderr.decode('utf-8', 'replace').strip().splitlines()
        raise RuntimeError('团队 TLS 证书处理失败：' + (message[-1] if message else str(result.returncode)))
    return result.returncode


def trusted(path, *, directory=False):
    info = path.lstat()
    is_expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not is_expected(info.st_mode) or path.resolve() != path or info.st_uid != 0 or info.st_mode & 0o022:
        raise RuntimeError('团队证书目录或文件的归属/权限异常：' + str(path))
    return info


def certificate_pin(config_dir):
    cert = Path(config_dir) / 'runtime/team/tls.crt'
    trusted(cert)
    encoded = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding='ascii'))
    return hashlib.sha256(encoded).hexdigest()


def ensure_certificate(config_dir, service_gid):
    """Run under the installer's maintenance lock as root. Return SHA-256 of the leaf DER."""
    runtime = Path(config_dir) / 'runtime'
    trusted(runtime, directory=True)
    team = runtime / 'team'
    present = os.path.lexists(team)
    if present:
        trusted(team, directory=True)
        cert, key = team / 'tls.crt', team / 'tls.key'
        for p in (cert, key):
            st = trusted(p)
            if st.st_gid != service_gid or not st.st_mode & 0o040 or (p == key and st.st_mode & 0o037):
                raise RuntimeError('请恢复团队证书文件的专用服务组和私钥权限：' + str(p))
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
        if openssl(['x509', '-in', cert, '-noout', '-checkend', '0'], check=False) == 0:
            return certificate_pin(config_dir)

    # Only publish a finished cert/key pair. Renewing an expired cert reuses its private key.
    with tempfile.TemporaryDirectory(prefix='.team-cert-', dir=runtime) as tmp:
        temp = Path(tmp)
        pair = temp / 'team'
        pair.mkdir(mode=0o700)
        config = temp / 'openssl.cnf'
        config.write_text(OPENSSL_CONFIG, encoding='ascii')
        cert = pair / 'tls.crt'
        key = team / 'tls.key' if present else pair / 'tls.key'
        args = ['req', '-new', '-x509', '-sha256', '-days', '3650', '-batch', '-config', config, '-out', cert]
        args.extend(['-key', key] if present else ['-newkey', 'rsa:3072', '-nodes', '-keyout', key])
        openssl(args)
        ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
        for p in ([cert] if present else [cert, key]):
            os.chown(p, 0, service_gid)
            os.chmod(p, 0o640)
            with p.open('r+b') as f:
                os.fsync(f.fileno())
        if present:
            cert.replace(team / 'tls.crt')
        else:
            os.chown(pair, 0, service_gid)
            pair.chmod(0o750)
            pair.rename(team)
    return certificate_pin(config_dir)
