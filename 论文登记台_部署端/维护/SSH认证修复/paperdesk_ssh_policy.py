#!/usr/bin/env python3
"""Administrator opt-in compatibility helper for PaperDesk's forced-command member account."""
import contextlib
import datetime
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile

if sys.platform.startswith("linux"):
    import fcntl
    import grp
    import pwd

USER = "paperdesk-view"
SITE = Path("/home/Paper_Registration")
HOME = SITE / "device-access"
CONFIG = Path("/etc/ssh/sshd_config")
BACKUPS = Path("/var/lib/paperdesk-ssh-policy")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
BEGIN = b"# BEGIN PaperDesk managed member SSH policy"
END = b"# END PaperDesk managed member SSH policy"
BLOCK = b"\n".join((BEGIN, b"Match User paperdesk-view", b"    AuthenticationMethods publickey",
                    b"    DisableForwarding yes", END, b""))
CRYPTO_OPTIONS = {"ciphers", "macs", "kexalgorithms", "hostkeyalgorithms", "casignaturealgorithms",
                  "pubkeyacceptedalgorithms", "pubkeyacceptedkeytypes", "hostbasedacceptedalgorithms",
                  "hostbasedacceptedkeytypes", "gssapikexalgorithms", "rekeylimit"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, missing_unit=False):
    result = subprocess.run([str(arg) for arg in args], stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=30, env=ENV)
    if result.returncode:
        if missing_unit and result.returncode in (1, 4):
            lines = result.stdout.splitlines()
            if "LoadState=not-found" in lines or re.fullmatch(
                    r"Unit [\w@.-]+ (?:could not be found|not found)\.", result.stderr.strip()):
                return "LoadState=not-found\nActiveState=inactive"
        detail = (result.stderr or result.stdout).strip()[:1200]
        raise ValueError(f"{Path(args[0]).name} 检查或操作失败 ({result.returncode})。{detail}")
    return result.stdout.strip()


def trusted(path, directory=False):
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        directory_expected = item != path or directory
        require((stat.S_ISDIR(info.st_mode) if directory_expected else stat.S_ISREG(info.st_mode))
                and info.st_uid == 0 and not info.st_mode & 0o022,
                f"路径需要为 root 管理的普通{'目录' if directory_expected else '文件'}：{item}")
    return info


def owned_account():
    def lookup(call):
        try:
            return call(USER)
        except KeyError:
            return None
    user, group = lookup(pwd.getpwnam), lookup(grp.getgrnam)
    if user is None and group is None and not os.path.lexists(HOME):
        return
    meta = SITE / "config/install.json"
    marker = HOME / "owner.json"
    trusted(meta)
    trusted(marker)
    site, owner = (json.loads(path.read_bytes()) for path in (meta, marker))
    require(site.get("format") == "paperdesk-native-v1" and re.fullmatch("[a-f0-9]{32}", site.get("owner", ""))
            and owner.get("owner") == site["owner"] and owner.get("format") == 1, "账号目录的站点归属不符。")
    ident = owner.get("identity")
    if user is None and group is None and ident is None:
        return
    require(user and group and 0 < user.pw_uid and 0 < group.gr_gid == user.pw_gid and not group.gr_mem
            and set(os.getgrouplist(USER, group.gr_gid)) == {group.gr_gid} and user.pw_dir == str(HOME)
            and user.pw_shell == str(HOME / "device-shell") and user.pw_gecos == "PaperDesk device " + site["owner"]
            and ident in (None, [user.pw_uid, group.gr_gid]), "专用账号或组归属不明，请管理员核对。")
    shadow = run("getent", "shadow", USER).split(":")
    require(len(shadow) >= 2 and shadow[:2] == [USER, "*"], "专用账号口令状态与登记台不符。")


def render_candidate(raw):
    if BEGIN in raw or END in raw:
        require(raw.endswith(BLOCK) and raw.count(BEGIN) == raw.count(END) == 1
                and (raw == BLOCK or raw[-len(BLOCK)-1:-len(BLOCK)] == b"\n"),
                "已有管理标记已修改或不在配置末尾，请管理员核对。")
        return raw
    return raw + (b"" if raw.endswith(b"\n") else b"\n") + BLOCK


def daemon_args(raw, executable):
    words = [v.decode() for v in raw.rstrip(b"\0").split(b"\0")]
    if len(words) == 1 and words[0].startswith("sshd: "):
        title = re.fullmatch(r"sshd: (.+?)(?: \[listener\](?: .*)?)?", words[0].strip())
        require(title is not None, "无法识别 SSH 监听进程标题。")
        words = shlex.split(title[1])
    require(words and (words[0] == "sshd" or os.path.realpath(words[0]) == os.path.realpath(executable)),
            "无法确认 SSH 主进程的启动参数。")
    flags, i = [], 1
    while i < len(words):
        flag = words[i]
        i += 1
        if flag in ("-D", "-e", "-q", "-i"):
            require(flag != "-i", "本工具仅支持常驻 sshd 服务。")
            continue
        if flag in ("-4", "-6"):
            flags.append(flag)
            continue
        name = flag[:2]
        require(name in ("-p", "-f", "-o"), f"无法验证现场 sshd 的 {name} 参数，请管理员核对。")
        value = flag[2:]
        if not value:
            require(i < len(words), "sshd 启动参数缺少值。")
            value, i = words[i], i + 1
        if name == "-f":
            require(value == str(CONFIG), "sshd 使用自定义配置路径，请管理员按现场配置处理。")
        elif name == "-o":
            option = value.split("=", 1)[0].split(" ", 1)[0].lower()
            require(option in CRYPTO_OPTIONS, f"sshd 命令行覆盖了 {option}，请管理员按现场策略处理。")
            flags.extend((name, value))
        else:
            require(value.isdigit() and 0 < int(value) <= 65535, "sshd 启动端口无效。")
            flags.extend((name, value))
    return flags


def active_daemon():
    services = {}
    for name in ("sshd.service", "ssh.service"):
        result = run("systemctl", "show", name, "-p", "Id", "-p", "LoadState", "-p", "ActiveState",
                     "-p", "CanReload", "-p", "MainPID", missing_unit=True)
        values = dict(line.split("=", 1) for line in result.splitlines() if "=" in line)
        if values.get("LoadState") == "not-found" or values.get("ActiveState") in ("inactive", "failed"):
            continue
        require(values.get("LoadState") == "loaded" and values.get("ActiveState") == "active",
                "SSH 服务配置或运行状态有待核对。")
        require(values.get("CanReload") == "yes" and values.get("Id") in ("sshd.service", "ssh.service"),
                "当前 SSH 服务不支持可验证的平滑重载。")
        pid = int(values["MainPID"])
        require(pid > 1, "无法取得 SSH 主进程。")
        services[pid] = values["Id"]
    require(len(services) == 1, "请管理员确认当前唯一的活动 SSH 服务。")
    pid, unit = next(iter(services.items()))
    proc = Path("/proc") / str(pid)
    exe = Path(os.path.realpath(proc / "exe"))
    require(exe.name == "sshd" and exe == Path(os.path.realpath(shutil.which("sshd", path=ENV["PATH"]) or "/")),
            "SSH 主进程与系统 sshd 不一致。")
    trusted(exe)
    return unit, exe, daemon_args((proc / "cmdline").read_bytes(), exe)


def parsed(text):
    values = {}
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        values.setdefault(name.lower(), value.strip())
    return values


def simple_methods(cfg):
    methods = cfg.get("authenticationmethods", "").lower().split()
    require(methods == ["any"] or "publickey" in methods,
            "现行 AuthenticationMethods 未允许单独公钥认证，请保留现场多因素策略并联系 SSH 管理员。")
    return methods


def needs_policy(cfg):
    methods = simple_methods(cfg)
    require(cfg.get("pubkeyauthentication") == "yes", "专用账号未获准公钥认证。")
    for name in ("authorizedkeyscommand", "trustedusercakeys", "forcecommand"):
        require(cfg.get(name) == "none", f"专用账号已有 {name}，请管理员核对。")
    for name in ("permituserenvironment", "permittunnel"):
        require(cfg.get(name) == "no", f"专用账号已有 {name}，请管理员核对。")
    keys = cfg.get("authorizedkeysfile", "").split()
    permitted = {".ssh/authorized_keys", "%h/.ssh/authorized_keys", str(HOME / ".ssh/authorized_keys")}
    require(permitted.intersection(keys) and set(keys) <= permitted.union(k + "2" for k in permitted),
            "存在不受登记台管理的授权密钥配置。")
    return (any("publickey" not in term.split(",") for term in methods) and cfg.get("disableforwarding") != "yes"
            and any(cfg.get(n, "") not in ("", "no") for n in
                    ("gssapiauthentication", "hostbasedauthentication", "kerberosauthentication")))


def contexts():
    parts = os.environ.get("SSH_CONNECTION", "").split()
    require(len(parts) == 4, "请在管理员 SSH 连接内运行，以便验证当前连接上下文。")
    peer, local = str(ipaddress.ip_address(parts[0])), str(ipaddress.ip_address(parts[2]))
    require(all(s.isdigit() and 0 < int(s) < 65536 for s in (parts[1], parts[3])), "SSH 端口上下文不合法。")
    base = f",host={peer},addr={peer}"
    full = f"{base},laddr={local},lport={int(parts[3])}"
    return [f"user={USER}{c}" for c in (base, full)], [None, "user=root"+full, "user=nobody"+full]


def effective(exe, flags, config, context):
    cmd = [exe, *flags, "-T", "-f", config]
    if context:
        cmd += ["-C", context]
    return run(*cmd)


def fingerprint(path):
    info = trusted(path)
    require(info.st_nlink == 1, "检测到硬链接，停止替换 SSH 配置。")
    attrs = {k: os.getxattr(path, k) for k in os.listxattr(path)}
    return info, attrs, path.read_bytes()


def unchanged(path, before):
    current = fingerprint(path)
    a, b = current[0], before[0]
    return ((a.st_dev, a.st_ino, a.st_ctime_ns) == (b.st_dev, b.st_ino, b.st_ctime_ns)
            and current[1:] == before[1:])


def dirsync(path):
    with contextlib.ExitStack() as scope:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        scope.callback(os.close, fd)
        os.fsync(fd)


def replace_config(content, previous, guard):
    info, attrs, _ = previous
    fd, name = tempfile.mkstemp(dir=CONFIG.parent, prefix=".paperdesk-")
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(content)
            out.flush()
            os.fchown(out.fileno(), info.st_uid, info.st_gid)
            os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
            for key in set(os.listxattr(path)) - set(attrs):
                os.removexattr(path, key)
            for key, value in attrs.items():
                if key not in os.listxattr(path) or os.getxattr(path, key) != value:
                    os.setxattr(path, key, value)
            os.fsync(out.fileno())
        staged = fingerprint(path)
        require(staged[1:] == (attrs, content) and stat.S_IMODE(staged[0].st_mode) == stat.S_IMODE(info.st_mode)
                and (staged[0].st_uid, staged[0].st_gid) == (info.st_uid, info.st_gid),
                "无法完整保留 SSH 配置的权限、ACL 或安全标签。")
        require(unchanged(CONFIG, guard), "验证期间 SSH 配置已变化，请重新生成预览。")
        os.replace(path, CONFIG)
    finally:
        path.unlink(missing_ok=True)


def snapshot(raw):
    trusted(BACKUPS.parent, True)
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    info = trusted(BACKUPS, True)
    require(stat.S_IMODE(info.st_mode) == 0o700, "备份目录必须仅允许 root 访问。")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    fd, name = tempfile.mkstemp(prefix=f"sshd_config-{stamp}-", dir=BACKUPS)
    with os.fdopen(fd, "wb") as file:
        file.write(raw)
        file.flush()
        os.fsync(file.fileno())
    dirsync(BACKUPS)
    return name


def maintain(action):
    require(sys.platform.startswith("linux") and os.geteuid() == 0, "请在 Linux 服务器使用管理员权限执行。")
    member, others = contexts()
    trusted(CONFIG.parent, True)
    with contextlib.ExitStack() as scope:
        lock = os.open(CONFIG.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        scope.callback(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX)
        owned_account()
        require(not os.path.lexists(HOME / ".ssh/authorized_keys2"), "专用账号目录存在其他授权密钥文件。")
        unit, exe, flags = active_daemon()
        before = fingerprint(CONFIG)
        raw = before[2]
        candidate = render_candidate(raw)
        run(exe, *flags, "-t", "-f", CONFIG)
        site = {c: effective(exe, flags, CONFIG, c) for c in others}
        live = [parsed(effective(exe, flags, CONFIG, c)) for c in member]
        needed = [needs_policy(cfg) for cfg in live]
        managed = candidate == raw
        if not managed and not any(needed):
            print("当前账号的有效策略已满足登记台预检。")
            if action == "plan":
                print("PAPERDESK_SSH_CHANGE=none")
            return
        # A new user-only rule must never bypass a fallback global MFA requirement.
        simple_methods(parsed(site[None]))

        def verify(path):
            run(exe, *flags, "-t", "-f", path)
            for c in others:
                require(effective(exe, flags, path, c) == site[c], "全局或其他账号的有效配置有差异，已停止。")
            for c in member:
                cfg = parsed(effective(exe, flags, path, c))
                require(cfg.get("authenticationmethods") == "publickey" and cfg.get("disableforwarding") == "yes"
                        and not needs_policy(cfg), "已有更早匹配的 SSH 规则优先，无法安全应用；请管理员核对。")

        if not managed:
            with tempfile.TemporaryDirectory(prefix="paperdesk-ssh-") as folder:
                tmp = Path(folder) / "sshd_config"
                tmp.write_bytes(candidate)
                verify(tmp)
        else:
            verify(CONFIG)
        print("已校验配置语法、当前 SSH 源地址及专用账号的有效规则。")
        print("仅为 paperdesk-view 指定 AuthenticationMethods publickey 和 DisableForwarding yes。")
        if action == "plan":
            print("PAPERDESK_SSH_CHANGE=" + ("reload" if managed else "required"))
            return
        require(unchanged(CONFIG, before) and active_daemon() == (unit, exe, flags), "SSH 服务或配置已变化，请重试。")
        owned_account()
        if managed:
            run("systemctl", "reload", unit)
            require(run("systemctl", "is-active", unit) == "active", "SSH 服务未报告活动。")
            verify(CONFIG)
            print("已重载并复核此前写入的专用账号规则。")
            return
        backup = snapshot(raw)
        print("原始配置备份：" + backup, flush=True)
        replace_config(candidate, before, before)
        try:
            committed = fingerprint(CONFIG)
            require(committed[2] == candidate, "替换后 SSH 配置已由其他操作更改。")
            dirsync(CONFIG.parent)
            verify(CONFIG)
            run("systemctl", "reload", unit)
            require(run("systemctl", "is-active", unit) == "active", "SSH 服务未报告活动。")
            require(unchanged(CONFIG, committed) and active_daemon() == (unit, exe, flags),
                    "重载期间 SSH 配置或运行参数发生变化。")
            verify(CONFIG)
        except BaseException as failure:
            try:
                require("committed" in locals() and committed[2] == candidate and unchanged(CONFIG, committed),
                        "配置已另行变更，需管理员根据备份核对。")
                replace_config(raw, before, committed)
                dirsync(CONFIG.parent)
                run(exe, *flags, "-t", "-f", CONFIG)
                run("systemctl", "reload", unit)
                require(run("systemctl", "is-active", unit) == "active", "回退后服务状态异常。")
            except BaseException as recovery:
                raise ValueError(f"应用失败：{failure}。回退需人工核实：{recovery}。备份：{backup}") from recovery
            raise ValueError(f"应用失败，已还原原配置并重载 SSH。原因：{failure}") from failure
        print("专用账号规则已生效。")


def main():
    try:
        require(len(sys.argv) == 2 and sys.argv[1] in ("plan", "apply"), "用法：paperdesk_ssh_policy.py plan|apply")
        action = sys.argv[1]
        maintain(action)
        print("PAPERDESK_SSH_POLICY_" + action.upper() + "_OK")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        print("专用账号 SSH 策略处理未完成：" + str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
