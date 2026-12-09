# Windows PowerShell 5.1. Only the registry loopback TLS port is forwarded.
# -F NUL ignores SSH configuration directives; system known_hosts, default user keys and ssh-agent still apply.
function Initialize-PdSshNative {
    if ('PaperDeskSshForward' -as [type]) { return }
    Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

public sealed class PaperDeskSshForward : IDisposable {
    private SafeFileHandle job, process;
    public int Port { get; private set; }
    public int ProcessId { get; private set; }
    public bool HasExited { get { return process == null || process.IsClosed || WaitForSingleObject(process,0) == 0; } }
    public uint ExitCode { get {
        uint exit;
        if (process == null || process.IsClosed || !GetExitCodeProcess(process,out exit)) throw new InvalidOperationException("SSH process is closed.");
        return exit;
    } }

    [StructLayout(LayoutKind.Sequential)] struct BasicLimits {
        public long processTime, jobTime;
        public uint flags;
        public UIntPtr minWorkingSet, maxWorkingSet;
        public uint active;
        public UIntPtr affinity;
        public uint priority, scheduling;
    }
    [StructLayout(LayoutKind.Sequential)] struct ExtendedLimits {
        public BasicLimits basic;
        public ulong readOps, writeOps, otherOps, readBytes, writeBytes, otherBytes;
        public UIntPtr processMemory, jobMemory, peakProcess, peakJob;
    }
    [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] struct Startup {
        public int cb;
        public string reserved, desktop, title;
        public int x,y,xsize,ysize,xcount,ycount,fill,flags;
        public short show, reservedSize;
        public IntPtr reservedPtr, stdin, stdout, stderr;
    }
    [StructLayout(LayoutKind.Sequential)] struct StartupEx { public Startup startup; public IntPtr attributes; }
    [StructLayout(LayoutKind.Sequential)] struct ProcessInfo {
        public IntPtr process, thread;
        public int pid, tid;
    }
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern SafeFileHandle CreateJobObject(IntPtr attrs,string name);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool SetInformationJobObject(SafeFileHandle job,int which,ref ExtendedLimits data,int size);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool InitializeProcThreadAttributeList(IntPtr attrs,int count,int flags,ref IntPtr bytes);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool UpdateProcThreadAttribute(IntPtr attrs,int flags,IntPtr attribute,IntPtr value,IntPtr size,IntPtr previous,IntPtr result);
    [DllImport("kernel32.dll")] static extern void DeleteProcThreadAttributeList(IntPtr attrs);
    [DllImport("kernel32.dll",CharSet=CharSet.Unicode,SetLastError=true)] static extern bool CreateProcess(
        string application,StringBuilder command,IntPtr procAttrs,IntPtr threadAttrs,bool inherit,uint flags,
        IntPtr environment,string directory,ref StartupEx startup,out ProcessInfo result);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool GetExitCodeProcess(SafeFileHandle proc,out uint exit);
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(SafeFileHandle handle,uint timeout);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
    [DllImport("iphlpapi.dll")] static extern uint GetExtendedTcpTable(IntPtr table,ref int bytes,bool order,int family,int tableClass,uint reserved);

    public static PaperDeskSshForward Open(string server,int sshPort,string user,int teamPort,bool batch) {
        if (sshPort < 1 || sshPort > 65535 || (teamPort != 443 && teamPort < 1024) || teamPort > 65535)
            throw new ArgumentOutOfRangeException("port");
        if (String.IsNullOrEmpty(user) || !System.Text.RegularExpressions.Regex.IsMatch(user,@"\A[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\z"))
            throw new ArgumentException("SSH username is invalid.");
        IPAddress ip;
        if (String.IsNullOrEmpty(server) || server.Length>253 || !System.Text.RegularExpressions.Regex.IsMatch(server,@"\A[A-Za-z0-9.:-]+\z"))
            throw new ArgumentException("SSH hostname is invalid.");
        if (IPAddress.TryParse(server,out ip)) {
            if (ip.AddressFamily==AddressFamily.InterNetwork && ip.ToString()!=server) throw new ArgumentException("Use dotted IPv4.");
            server=ip.ToString();
        } else {
            server=server.TrimEnd('.');
            if (System.Uri.CheckHostName(server)!=UriHostNameType.Dns || server.StartsWith("-") || server.Contains(":"))
                throw new ArgumentException("SSH hostname is invalid.");
        }
        string system=Environment.Is64BitOperatingSystem && !Environment.Is64BitProcess ? "Sysnative" : "System32";
        string exe=System.IO.Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows),system,"OpenSSH","ssh.exe");
        if (!System.IO.File.Exists(exe)) throw new System.IO.FileNotFoundException("Windows OpenSSH Client (ssh.exe) is required.");
        int port=CandidatePort();
        string common="-F NUL -N -T -o ExitOnForwardFailure=yes -o ForwardAgent=no -o ForwardX11=no -o GatewayPorts=no "
            + "-o PermitLocalCommand=no -o UpdateHostKeys=no -o ConnectionAttempts=1 -o ConnectTimeout=20 "
            + "-o ServerAliveInterval=20 -o ServerAliveCountMax=3 ";
        string auth=batch ? "-n -o BatchMode=yes -o StrictHostKeyChecking=yes -o PasswordAuthentication=no -o KbdInteractiveAuthentication=no "
                          : "-o BatchMode=no -o StrictHostKeyChecking=ask ";
        string args=common + auth + "-L 127.0.0.1:" + port + ":127.0.0.1:" + teamPort
            + " -p " + sshPort + " -l " + user + " " + server;
        return Start(exe,args,port,batch);
    }

    // Create SSH in a private kill-on-close job. Only our process holds the job handle.
    private static PaperDeskSshForward Start(string application,string arguments,int port,bool batch) {
        var result = new PaperDeskSshForward();
        try {
            result.Port=port;
            result.job=CreateJobObject(IntPtr.Zero,null);
            if (result.job.IsInvalid) throw new Win32Exception();
            var limits=new ExtendedLimits();
            limits.basic.flags=0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if (!SetInformationJobObject(result.job,9,ref limits,Marshal.SizeOf(typeof(ExtendedLimits)))) throw new Win32Exception();
            // Windows attaches the private job as part of CreateProcess, before SSH executes.
            IntPtr bytes=IntPtr.Zero;
            InitializeProcThreadAttributeList(IntPtr.Zero,1,0,ref bytes);
            if (bytes == IntPtr.Zero) throw new Win32Exception();
            IntPtr attributes=Marshal.AllocHGlobal(bytes);
            IntPtr value=Marshal.AllocHGlobal(IntPtr.Size);
            bool initialized=false;
            try {
                if (!InitializeProcThreadAttributeList(attributes,1,0,ref bytes)) throw new Win32Exception();
                initialized=true;
                Marshal.WriteIntPtr(value,result.job.DangerousGetHandle());
                if (!UpdateProcThreadAttribute(attributes,0,new IntPtr(0x2000D),value,new IntPtr(IntPtr.Size),IntPtr.Zero,IntPtr.Zero))
                    throw new Win32Exception();
                var startup=new StartupEx();
                startup.startup.cb=Marshal.SizeOf(typeof(StartupEx));
                startup.attributes=attributes;
                ProcessInfo info;
                uint flags=0x00080000u | (batch ? 0x08000000u : 0u); // EXTENDED_STARTUPINFO_PRESENT, optional CREATE_NO_WINDOW
                var cmd=new StringBuilder("\"" + application + "\" " + arguments);
                if (!CreateProcess(application,cmd,IntPtr.Zero,IntPtr.Zero,false,flags,IntPtr.Zero,null,ref startup,out info))
                    throw new Win32Exception();
                result.process=new SafeFileHandle(info.process,true);
                CloseHandle(info.thread);
                result.ProcessId=info.pid;
            } finally {
                if (initialized) DeleteProcThreadAttributeList(attributes);
                Marshal.FreeHGlobal(value);
                Marshal.FreeHGlobal(attributes);
            }
            return result;
        } catch { result.Dispose(); throw; }
    }

    private static int CandidatePort() {
        var listener=new TcpListener(IPAddress.Loopback,0);
        listener.ExclusiveAddressUse=true;
        try { listener.Start(1); return ((IPEndPoint)listener.LocalEndpoint).Port; }
        finally { listener.Stop(); }
    }

    // 0 = not listening, 1 = owned by this SSH process on IPv4 loopback, -1 = port collision.
    public int ListenerState() {
        int size=0;
        uint code=GetExtendedTcpTable(IntPtr.Zero,ref size,false,2,3,0); // TCP_TABLE_OWNER_PID_LISTENER
        if (code != 122 && code != 0) throw new Win32Exception((int)code);
        for (int attempt=0; attempt<4; attempt++) {
            int capacity=size;
            IntPtr table=Marshal.AllocHGlobal(capacity);
            try {
                code=GetExtendedTcpTable(table,ref size,false,2,3,0);
                if (code == 122) continue;
                if (code != 0) throw new Win32Exception((int)code);
                int count=Marshal.ReadInt32(table);
                if (count < 0 || count > (capacity-4)/24) throw new InvalidOperationException("Invalid TCP table.");
                int state=0;
                for (int n=0; n<count; n++) {
                    int row=4+n*24;
                    int address=Marshal.ReadInt32(table,row+4);
                    int rawPort=Marshal.ReadInt32(table,row+8);
                    int port=((rawPort & 255)<<8) | ((rawPort>>8) & 255);
                    if (port != Port || (address != 0x0100007f && address != 0)) continue;
                    int pid=Marshal.ReadInt32(table,row+20);
                    if (pid != ProcessId || address != 0x0100007f) return -1;
                    state=1;
                }
                return state;
            } finally { Marshal.FreeHGlobal(table); }
        }
        throw new InvalidOperationException("TCP table changed during verification.");
    }

    public void Dispose() {
        if (job != null && !job.IsClosed) job.Dispose();
        if (process != null && !process.IsClosed) {
            WaitForSingleObject(process,2000);
            process.Dispose();
        }
    }
}
'@
}

function Open-PdSshTunnel {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Server,
        [Parameter(Mandatory)][ValidateRange(1,65535)][int]$SshPort,
        [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}$')][string]$UserName,
        [Parameter(Mandatory)][ValidateScript({$_ -eq 443 -or ($_ -ge 1024 -and $_ -le 65535)})][int]$TeamPort,
        [switch]$Batch
    )
    Initialize-PdSshNative
    $limit = if ($Batch) { 35 } else { 180 }
    for ($attempt = 0; $attempt -lt 3; $attempt++) {
        $forward = $null
        try {
            try { $forward = [PaperDeskSshForward]::Open($Server,$SshPort,$UserName,$TeamPort,$Batch.IsPresent) }
            catch { throw ('无法启动 Windows 系统 OpenSSH 隧道。请确认已安装 OpenSSH 客户端并核对目标地址、SSH 用户名和端口。系统信息：' + $_.Exception.GetBaseException().Message) }
            $clock = [Diagnostics.Stopwatch]::StartNew()
            do {
                $state = $forward.ListenerState()
                if ($state -lt 0) { break }  # Only retry a demonstrated collision, never stop its owner.
                if ($forward.HasExited) {
                    $code = $forward.ExitCode
                    if ($Batch) { throw "无人值守 SSH 已退出（退出码 $code）。请确认运行任务的 Windows 用户已信任该主机的 SSH 指纹，可用密钥或 ssh-agent 登录，且服务器允许本地端口转发。" }
                    throw "SSH 已退出（退出码 $code）。请查看上方系统 SSH 提示，核对地址、主机指纹、登录凭据和端口转发权限。"
                }
                if ($state -eq 1) {
                    $result = $forward
                    $forward = $null
                    return $result
                }
                Start-Sleep -Milliseconds 150
            } while ($clock.Elapsed.TotalSeconds -lt $limit)
            if ($state -ge 0) { throw "等待 SSH 登录和本地转发超时（$limit 秒）。请确认服务器可达、身份验证已完成。" }
        } finally { if ($null -ne $forward) { $forward.Dispose() } }
    }
    throw '连续三次选取的本机临时端口都被其他程序占用，请稍后重试。'
}

function Close-PdSshTunnel {
    param($Tunnel)
    if ($null -ne $Tunnel) { $Tunnel.Dispose() }
}
