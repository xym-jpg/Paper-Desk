"""Native Linux entry point for the paper registry and classification administrators."""
import argparse
from contextlib import ExitStack, closing
import getpass
import ipaddress
from http.server import ThreadingHTTPServer
import json
import re
from pathlib import Path
import sqlite3
import ssl
import sys
import threading
import warnings

# -I excludes the script directory. Import only the installed, read-only application.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_feed
import category_auth
import paper_app


ROOT = Path('/home/Paper_Registration')


def password_pair(prompt):
    if not sys.stdin.isatty():
        raise ValueError('请在交互终端中设置密码。')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt)
            if not 8 <= len(value) <= 256:
                raise ValueError('密码长度须为 8 至 256 个字符。')
            if value != getpass.getpass('请再次输入密码：'):
                raise ValueError('两次输入的密码不同。')
        except getpass.GetPassWarning as error:
            raise ValueError('终端无法隐藏密码输入，请重新打开交互终端。') from error
    return value


def peer_ip(address):
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def peer_allowed(address, networks):
    ip = peer_ip(address)
    return ip.is_loopback or any(ip in network for network in networks)


class SiteHandler(paper_app.Handler):
    def send(self, status, payload, mime='application/json; charset=utf-8', headers=None):
        headers = dict(headers or {})
        if status == 200 and self.command == 'GET' and mime.startswith('text/html'):
            headers['X-Paperdesk-Page'] = 'registry-v1'
        if self.server.tls and not self.server.team and 'Set-Cookie' in headers:
            headers['Set-Cookie'] += '; Secure'
        super().send(status, payload, mime, headers)

    def dispatch(self):
        try:
            if self.server.tls and not peer_allowed(self.client_address[0], self.server.networks):
                detail = {'error': '请通过允许的内网或 VPN 网段访问。'}
                if self.server.team:
                    detail['client_ip'] = str(peer_ip(self.client_address[0]))
                self.send(403, detail)
                return
            hosts = self.headers.get_all('Host', [])
            origin = self.server.browser_origin(hosts[0].lower()) if len(hosts) == 1 else None
            if origin is None:
                self.send(403, {'error': '站点地址无效。'})
                return
            if self.command == 'GET' and self.path == '/_lb/ready':
                # mode=ro prevents a missing database silently becoming an empty one.
                uri = paper_app.DB.resolve().as_uri() + '?mode=ro'
                with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
                    db.execute('SELECT id FROM papers LIMIT 1').fetchone()
                    db.execute('SELECT username_key FROM category_admins LIMIT 1').fetchone()
                self.send(200, {'ok': True}, headers={'X-Paperdesk-Wizard': 'public-v1'})
                return
            origins = self.headers.get_all('Origin', [])
            if origins and origins != [origin]:
                self.send(403, {'error': '请在登记页内操作。'})
                return
            if self.command != 'GET' and (not origins or 'cross-site' in self.headers.get_all('Sec-Fetch-Site', [])):
                self.send(403, {'error': '请在登记页内操作。'})
                return
            if (len(self.headers.get_all('Content-Length', [])) > 1
                    or self.headers.get('Transfer-Encoding')):
                self.send(400, {'error': '请求长度无效。'})
                return
            if self.server.backup_enabled and backup_feed.dispatch(self, self.server.registry_root):
                return
            super().dispatch()
        except category_auth.AuthError as error:
            self.send(error.status, {'error': str(error)})
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError):
            self.send(503, {'error': '站点数据暂时不可用。'})

    do_GET = do_POST = do_PUT = do_DELETE = dispatch


class SiteServer(ThreadingHTTPServer):
    # Limit concurrent bodies, including 20 MiB file uploads, and TLS handshakes.
    request_queue_size = 32

    def __init__(self, bind, hosts, tls=None, networks=(), *, team=False, root=ROOT):
        self.hosts, self.tls, self.networks = hosts, tls, networks
        self.team, self.registry_root = team, root
        self.backup_enabled = team
        self.slots = threading.BoundedSemaphore(12)
        super().__init__(bind, SiteHandler)

    def browser_origin(self, host):
        if self.team:
            # The pinned TLS client forwards the loopback browser stream byte for byte.
            # Each PC can use a different available local port on its loopback interface.
            authority = re.fullmatch(r'(?:localhost|127\.0\.0\.1):([1-9][0-9]{3,4})', host)
            if authority and 1024 <= int(authority[1]) <= 65535:
                return 'http://' + host
            return None
        if host not in self.hosts:
            return None
        if self.tls:
            return 'https://' + (host[:-4] if host.endswith(':443') else host)
        return 'http://' + host

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            request.settimeout(30)
            if self.tls:
                try:
                    request = self.tls.wrap_socket(request, server_side=True)
                except (ssl.SSLError, OSError):
                    self.shutdown_request(request)
                    return
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


def serve(root):
    if not paper_app.DB.is_file():
        raise ValueError('论文数据库缺失，请恢复数据后启动。')
    config = root / 'config'
    options = json.loads((config / 'site.json').read_text(encoding='utf-8'))
    port = options['port']
    team_port = options['team_port']
    if (options.get('ssh_only') is not True or options.get('web') or options.get('member_port')
            or type(team_port) is not int or not (team_port == 443 or 1024 <= team_port <= 65535)
            or team_port == port):
        raise ValueError('站点配置与本机 SSH 入口不匹配。')
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    tls_dir = config / 'runtime' / 'team'
    context.load_cert_chain(tls_dir / 'tls.crt', tls_dir / 'tls.key')
    with ExitStack() as stack:
        local = stack.enter_context(SiteServer(('127.0.0.1', port),
                                   {f'localhost:{port}', f'127.0.0.1:{port}'}))
        team = stack.enter_context(SiteServer(('127.0.0.1', team_port), set(), context,
                                             team=True, root=root))
        worker = threading.Thread(target=team.serve_forever, daemon=True)
        worker.start()
        stack.callback(team.shutdown)
        local.serve_forever()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest='operation', required=True)
    for action in ('init', 'serve', 'category-admin'):
        cmd = subs.add_parser(action)
        cmd.add_argument('--root', type=Path, default=ROOT)
        if action == 'category-admin':
            cmd.add_argument('--action', choices=('ensure', 'set', 'remove', 'list'), default='ensure')
            cmd.add_argument('username', nargs='?')
    args = parser.parse_args()
    root = args.root.resolve()
    paper_app.DB = root / 'data' / 'papers.sqlite3'
    if args.operation == 'init':
        paper_app.initialize()
        with closing(paper_app.connect()) as db, db:
            if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('数据库完整性检查未通过。')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('数据库存在无效引用。')
            db.execute('PRAGMA journal_mode=WAL')
    elif args.operation == 'category-admin':
        if not paper_app.DB.is_file():
            raise ValueError('数据库尚未初始化。')
        with closing(paper_app.connect()) as db, db:
            if args.action == 'list':
                for name in category_auth.list_admins(db):
                    print(name)
                return
            key, _ = category_auth.username_parts(args.username)
            if args.action == 'remove':
                if not category_auth.remove_admin(db, args.username):
                    raise ValueError('分类管理员不存在。')
                return
            existing = db.execute('SELECT 1 FROM category_admins WHERE username_key=?', (key,)).fetchone()
            if args.action == 'set' or not existing:
                category_auth.set_admin(db, args.username, password_pair('分类管理员密码：'))
    else:
        serve(root)


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as error:
        sys.exit('操作未完成：' + str(error))
