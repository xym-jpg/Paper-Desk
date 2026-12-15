# Windows PowerShell 5.1. Authenticated, fixed-destination device access.
function Initialize-PdDeviceTransport {
    if ('PaperDeskDeviceTunnel' -as [type]) { return }
    Add-Type -ErrorAction Stop -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Win32.SafeHandles;

// One loopback connection carries one TLS session to the registered site's forced SSH command.
public sealed class PaperDeskDeviceTunnel : IDisposable {
    readonly object gate = new object();
    readonly HashSet<TcpClient> clients = new HashSet<TcpClient>();
    readonly SemaphoreSlim slots = new SemaphoreSlim(8,8);
    readonly TcpListener listener = new TcpListener(IPAddress.Loopback,0);
    readonly string exe, arguments, directory;
    SafeFileHandle job;
    Channel warm;
    bool closed;
    public int Port { get; private set; }
    public bool HasExited { get { lock (gate) { return closed; } } }

    static Exception Problem(string kind,string text) {
        Exception e=new IOException(text);
        e.Data["PaperDeskDeviceFailure"]=kind;
        return e;
    }
    static void Background(ThreadStart work) {
        var thread=new Thread(work);
        thread.IsBackground=true;
        thread.Start();
    }
    static string Host(string input) {
        if (String.IsNullOrEmpty(input) || input.Length>253 || !Regex.IsMatch(input,@"\A[A-Za-z0-9.:-]+\z"))
            throw Problem("local","SSH 地址格式无效。");
        IPAddress ip;
        if (IPAddress.TryParse(input,out ip)) {
            if (ip.AddressFamily==AddressFamily.InterNetwork && input!=ip.ToString()) throw Problem("local","请输入点分十进制 IPv4 地址。");
            return ip.ToString();
        }
        string host=input.TrimEnd('.');
        foreach (string label in host.Split('.')) {
            if (!Regex.IsMatch(label,@"\A[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\z"))
                throw Problem("local","SSH 主机名格式无效。");
        }
        return host;
    }
    static string InputFile(string input) {
        if (String.IsNullOrWhiteSpace(input) || !Path.IsPathRooted(input)) throw Problem("local","设备文件须为绝对路径。");
        string full=Path.GetFullPath(input);
        if (!File.Exists(full) || !Regex.IsMatch(Path.GetFileName(full),@"\A[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}\z"))
            throw Problem("local","缺少设备密钥或站点主机指纹文件。");
        return full;
    }
    PaperDeskDeviceTunnel(string server,int port,string keyPath,string knownHosts) {
        server=Host(server);
        if (port<1 || port>65535) throw Problem("local","SSH 端口格式无效。");
        keyPath=InputFile(keyPath);
        knownHosts=InputFile(knownHosts);
        directory=Path.GetDirectoryName(keyPath);
        if (!String.Equals(directory,Path.GetDirectoryName(knownHosts),StringComparison.OrdinalIgnoreCase)
            || String.Equals(keyPath,knownHosts,StringComparison.OrdinalIgnoreCase))
            throw Problem("local","密钥与主机指纹须放在该设备的同一专用目录。");
        string system=Environment.Is64BitOperatingSystem && !Environment.Is64BitProcess ? "Sysnative" : "System32";
        exe=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows),system,"OpenSSH","ssh.exe");
        if(!File.Exists(exe)) throw Problem("local","此电脑需要安装 Windows OpenSSH 客户端。");
        // Fixed safe base names relative to the native working directory preserve Unicode, spaces and % in profile paths.
        arguments="-F NUL -T -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o PreferredAuthentications=publickey "
            +"-o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=none -o UpdateHostKeys=no -o VerifyHostKeyDNS=no "
            +"-o ForwardAgent=no -o ForwardX11=no -o ClearAllForwardings=yes -o PermitLocalCommand=no "
            +"-o ConnectionAttempts=1 -o ConnectTimeout=12 -o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o LogLevel=ERROR "
            +"-o UserKnownHostsFile=./"+Path.GetFileName(knownHosts)+" -i ./"+Path.GetFileName(keyPath)
            +" -p "+port.ToString(System.Globalization.CultureInfo.InvariantCulture)+" -l paperdesk-view "+server+" paperdesk-web";
    }
    public static PaperDeskDeviceTunnel Open(string server,int port,string keyPath,string knownHosts) {
        var t=new PaperDeskDeviceTunnel(server,port,keyPath,knownHosts);
        try {
            t.job=CreateJobObject(IntPtr.Zero,null);
            if (t.job.IsInvalid) throw new Win32Exception();
            var limits=new ExtendedLimits();
            limits.basic.flags=0x2000; // JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if (!SetInformationJobObject(t.job,9,ref limits,Marshal.SizeOf(typeof(ExtendedLimits)))) throw new Win32Exception();
            t.warm=t.StartReady();
            t.listener.ExclusiveAddressUse=true;
            t.listener.Start(32);
            t.Port=((IPEndPoint)t.listener.LocalEndpoint).Port;
            Background(t.AcceptLoop);
            return t;
        } catch { t.Dispose(); throw; }
    }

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
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(SafeFileHandle handle,uint timeout);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);


    [StructLayout(LayoutKind.Sequential)] struct SecurityAttrs { public int size; public IntPtr descriptor; public int inherit; }
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool CreatePipe(out SafeFileHandle read,out SafeFileHandle write,ref SecurityAttrs attrs,int size);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool SetHandleInformation(SafeFileHandle handle,uint mask,uint flags);
    [DllImport("kernel32.dll",SetLastError=true)] static extern bool GetExitCodeProcess(SafeFileHandle process,out uint code);
    [DllImport("kernel32.dll")] static extern bool TerminateProcess(SafeFileHandle handle,uint code);

    static void Pipe(bool input,out SafeFileHandle parent,out SafeFileHandle child) {
        var sa=new SecurityAttrs {size=Marshal.SizeOf(typeof(SecurityAttrs)),inherit=1};
        SafeFileHandle read,write;
        if(!CreatePipe(out read,out write,ref sa,65536)) throw new Win32Exception();
        parent=input?write:read;
        child=input?read:write;
        if(!SetHandleInformation(parent,1,0)) { int code=Marshal.GetLastWin32Error(); parent.Dispose(); child.Dispose(); throw new Win32Exception(code); }
    }
    // The explicit inheritance list excludes all other sockets and handles. Windows attaches the job atomically at launch.
    SafeFileHandle Launch(SafeFileHandle input,SafeFileHandle output,SafeFileHandle error) {
        IntPtr size=IntPtr.Zero;
        InitializeProcThreadAttributeList(IntPtr.Zero,2,0,ref size);
        if (size==IntPtr.Zero) throw new Win32Exception();
        IntPtr attrs=Marshal.AllocHGlobal(size), values=IntPtr.Zero;
        bool initialized=false;
        try {
            values=Marshal.AllocHGlobal(4*IntPtr.Size);
            if (!InitializeProcThreadAttributeList(attrs,2,0,ref size)) throw new Win32Exception();
            initialized=true;
            Marshal.WriteIntPtr(values,0,job.DangerousGetHandle());
            Marshal.WriteIntPtr(values,IntPtr.Size,input.DangerousGetHandle());
            Marshal.WriteIntPtr(values,2*IntPtr.Size,output.DangerousGetHandle());
            Marshal.WriteIntPtr(values,3*IntPtr.Size,error.DangerousGetHandle());
            if (!UpdateProcThreadAttribute(attrs,0,new IntPtr(0x2000D),values,new IntPtr(IntPtr.Size),IntPtr.Zero,IntPtr.Zero)
                || !UpdateProcThreadAttribute(attrs,0,new IntPtr(0x20002),IntPtr.Add(values,IntPtr.Size),new IntPtr(3*IntPtr.Size),IntPtr.Zero,IntPtr.Zero))
                throw new Win32Exception();
            var si=new StartupEx();
            si.startup.cb=Marshal.SizeOf(typeof(StartupEx));
            si.startup.flags=0x100; // STARTF_USESTDHANDLES
            si.startup.stdin=input.DangerousGetHandle(); si.startup.stdout=output.DangerousGetHandle(); si.startup.stderr=error.DangerousGetHandle();
            si.attributes=attrs;
            ProcessInfo pi;
            var cmd=new StringBuilder("\""+exe+"\" "+arguments);
            if (!CreateProcess(exe,cmd,IntPtr.Zero,IntPtr.Zero,true,0x08080000u,IntPtr.Zero,directory,ref si,out pi)) throw new Win32Exception();
            CloseHandle(pi.thread);
            return new SafeFileHandle(pi.process,true);
        } finally {
            if (initialized) DeleteProcThreadAttributeList(attrs);
            if(values!=IntPtr.Zero) Marshal.FreeHGlobal(values);
            Marshal.FreeHGlobal(attrs);
        }
    }

    sealed class Channel : IDisposable {
        SafeFileHandle process;
        FileStream input, output, error;
        readonly StringBuilder diagnostic=new StringBuilder();
        Thread stderrThread;
        int disposed;
        public static Channel Start(PaperDeskDeviceTunnel owner) {
            var c=new Channel();
            SafeFileHandle pi=null,po=null,pe=null,ci=null,co=null,ce=null;
            try {
                Pipe(true,out pi,out ci); Pipe(false,out po,out co); Pipe(false,out pe,out ce);
                c.process=owner.Launch(ci,co,ce);
                c.input=new FileStream(pi,FileAccess.Write,65536,false); pi=null;
                c.output=new FileStream(po,FileAccess.Read,65536,false); po=null;
                c.error=new FileStream(pe,FileAccess.Read,1024,false); pe=null;
                c.stderrThread=new Thread(c.DrainError);
                c.stderrThread.IsBackground=true;
                c.stderrThread.Start();
                return c;
            } catch { c.Dispose(); throw; }
            finally {
                foreach(var h in new[]{ci,co,ce,pi,po,pe}) if(h!=null) h.Dispose();
            }
        }
        void DrainError() {
            try {
                var buffer=new byte[1024];
                int n;
                while ((n=error.Read(buffer,0,buffer.Length))>0) {
                    lock(diagnostic) {
                        diagnostic.Append(Encoding.UTF8.GetString(buffer,0,n));
                        if(diagnostic.Length>8192) diagnostic.Remove(0,diagnostic.Length-8192);
                    }
                }
            } catch (IOException) {} catch (ObjectDisposedException) {}
        }
        public void VerifyReady() {
            // Preserve bytes after the sentinel in this very FileStream's buffer for the TLS reader.
            byte[] marker=Encoding.ASCII.GetBytes("PAPERDESK_DEVICE_READY\n");
            bool ok=false;
            var check=new Thread(delegate(){
                try { foreach(byte b in marker) if(output.ReadByte()!=b) return; ok=true; }
                catch (IOException) {} catch (ObjectDisposedException) {}
            });
            check.IsBackground=true; check.Start();
            if(!check.Join(24000)) throw Problem("network","等待服务器 SSH 入口响应超时。");
            if(ok) return;
            stderrThread.Join(1000);
            string log;
            lock(diagnostic) { log=diagnostic.ToString().ToLowerInvariant(); }
            uint exitCode;
            bool sshFailure=WaitForSingleObject(process,750)==0 && GetExitCodeProcess(process,out exitCode) && exitCode==255;
            throw DiagnoseFailure(log,sshFailure);
        }
        static Exception DiagnoseFailure(string log,bool sshFailure) {
            if(log.Contains("host key verification failed") || log.Contains("host identification has changed") || log.Contains("host key type found") || log.Contains("host key is known"))
                return Problem("hostkey","SSH 主机身份验证失败，请管理员核对服务器主机密钥并重新生成成员包。");
            if(log.Contains("bad permissions") || log.Contains("unprotected private key") || log.Contains("invalid format") || log.Contains("load key") || log.Contains("identity file") && log.Contains("not accessible"))
                return Problem("local","Windows OpenSSH 无法读取此设备的私钥，请检查本机私钥文件及权限。");
            if(log.Contains("permission denied") || log.Contains("authentication failed"))
                return Problem("auth","服务器未接受本机的设备公钥。");
            if(log.Contains("could not resolve hostname"))
                return Problem("network","无法解析服务器 SSH 主机名。");
            if(log.Contains("timed out") || log.Contains("connection timeout") || log.Contains("超时"))
                return Problem("network","连接服务器 SSH 端口超时。");
            if(log.Contains("unreachable") || log.Contains("no route to host") || log.Contains("network is down") || log.Contains("不可达") || log.Contains("无法访问的网络") || log.Contains("无法访问的主机"))
                return Problem("network","无法通过当前网络到达服务器 SSH 端口。");
            if(log.Contains("connection refused") || log.Contains("积极拒绝"))
                return Problem("ssh","服务器 SSH 端口拒绝连接，请管理员核对端口与 SSH 服务。");
            if(sshFailure || log.Contains("connect to host") || log.Contains("kex_exchange_identification") || log.Contains("connection reset"))
                return Problem("ssh","SSH 连接未能建立，请管理员核对 SSH 端口、服务和连接配置。");
            return Problem("bridge","服务器没有返回登记台设备入口的就绪标记，请管理员检查设备访问配置及论文服务。");
        }
        public void Relay(TcpClient tcp) {
            var net=tcp.GetStream();
            // Socket -> SSH stdin and SSH stdout -> socket run independently, preserving TLS half-closes.
            Background(delegate() {
                try {
                    byte[] bytes=new byte[65536];
                    int n;
                    while ((n=net.Read(bytes,0,bytes.Length))>0) { input.Write(bytes,0,n); input.Flush(); }
                } catch(IOException) {} catch(ObjectDisposedException) {}
                finally { try { input.Dispose(); } catch(IOException) {} catch(ObjectDisposedException) {} }
            });
            output.CopyTo(net,65536); // Serve closes the socket on SSH EOF and wakes any pending upload.
        }
        public void Dispose() {
            if(Interlocked.Exchange(ref disposed,1)!=0) return;
            if(process!=null && !process.IsInvalid) {
                if(WaitForSingleObject(process,0)!=0) TerminateProcess(process,1);
                WaitForSingleObject(process,1000);
                process.Dispose();
            }
            foreach(var stream in new[]{input,output,error}) {
                if(stream!=null) try { stream.Dispose(); } catch(IOException) {}
            }
        }
    }

    Channel StartReady() {
        Channel c;
        lock(gate) {
            if(closed) throw new ObjectDisposedException("device tunnel");
            c=Channel.Start(this);
        }
        try { c.VerifyReady(); return c; }
        catch { c.Dispose(); throw; }
    }
    void AcceptLoop() {
        try {
            while(true) {
                slots.Wait();
                TcpClient tcp=null;
                try {
                    tcp=listener.AcceptTcpClient();
                    tcp.NoDelay=true;
                    lock(gate) {
                        if(closed) throw new ObjectDisposedException("device tunnel");
                        clients.Add(tcp);
                    }
                    TcpClient active=tcp;
                    Background(delegate(){ Serve(active); });
                    tcp=null; // Serve now releases the slot.
                } catch {
                    if(tcp!=null) { tcp.Close(); lock(gate) {clients.Remove(tcp);} }
                    slots.Release();
                    throw;
                }
            }
        } catch(SocketException) {} catch(InvalidOperationException) {}
        finally { Dispose(); }
    }
    void Serve(TcpClient tcp) {
        Channel c=null;
        try {
            lock(gate) { c=warm; warm=null; }
            if(c==null) c=StartReady();
            c.Relay(tcp);
        } catch(IOException) {} catch(InvalidOperationException) {} catch(Win32Exception) {}
        finally {
            tcp.Close();
            if(c!=null) c.Dispose();
            lock(gate) {clients.Remove(tcp);}
            slots.Release();
        }
    }
    public void Dispose() {
        Channel initial;
        lock(gate) {
            if(closed) return;
            closed=true;
            listener.Stop();
            if(job!=null) job.Dispose();
            foreach(TcpClient tcp in clients) tcp.Close();
            initial=warm; warm=null;
        }
        if(initial!=null) initial.Dispose();
    }
}
'@
}

function Open-PdDeviceTunnel {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$Server,
        [Parameter(Mandatory)][ValidateRange(1,65535)][int]$SshPort,
        [Parameter(Mandatory)][string]$KeyPath,
        [Parameter(Mandatory)][string]$KnownHostsPath
    )
    Initialize-PdDeviceTransport
    return [PaperDeskDeviceTunnel]::Open($Server,$SshPort,$KeyPath,$KnownHostsPath)
}
