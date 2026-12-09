using System;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Net.Security;
using System.Security.Authentication;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

// This relay has exactly one upstream. The fingerprint comes from the administrator's authenticated deployment.
public sealed class PaperDeskTeamRelay : IDisposable
{
    private readonly string server;
    private readonly int remotePort;
    private readonly byte[] expected;
    private readonly TcpListener listener;
    private readonly SemaphoreSlim slots = new SemaphoreSlim(24);
    private readonly CancellationTokenSource stopped = new CancellationTokenSource();
    private volatile string lastConnectionFailure;
    public string LastConnectionFailure { get { return lastConnectionFailure; } }
    public int Port { get { return ((IPEndPoint)listener.LocalEndpoint).Port; } }

    public PaperDeskTeamRelay(string host, int upstreamPort, string sha256, int preferredPort)
    {
        if (upstreamPort < 1 || upstreamPort > 65535 || preferredPort < 0 || preferredPort > 65535 ||
            sha256 == null || !Regex.IsMatch(sha256, @"\A[a-fA-F0-9]{64}\z"))
            throw new ArgumentException("Invalid PaperDesk endpoint");
        server = host;
        remotePort = upstreamPort;
        expected = new byte[32];
        for (int i = 0; i < 32; i++) expected[i] = Convert.ToByte(sha256.Substring(2*i,2),16);
        try { listener = Bind(preferredPort); }
        catch (SocketException e) {
            if (e.SocketErrorCode != SocketError.AddressAlreadyInUse &&
                e.SocketErrorCode != SocketError.AccessDenied) throw;
            listener = Bind(0);
        }
    }

    private static TcpListener Bind(int port)
    {
        var instance = new TcpListener(IPAddress.Loopback, port);
        instance.ExclusiveAddressUse = true;
        try { instance.Start(32); }
        catch { instance.Stop(); throw; }
        return instance;
    }

    private string CertificateFailure(X509Certificate cert)
    {
        if (cert == null) return "TLS peer supplied no certificate";
        using (var leaf = new X509Certificate2(cert))
        using (var hash = SHA256.Create()) {
            DateTime now = DateTime.UtcNow;
            if (now < leaf.NotBefore.ToUniversalTime() || now > leaf.NotAfter.ToUniversalTime()) return "TLS certificate is outside its validity period";
            byte[] digest = hash.ComputeHash(leaf.RawData);
            int diff = 0;
            for (int i = 0; i < expected.Length; i++) diff |= expected[i] ^ digest[i];
            return diff == 0 ? null : "TLS certificate SHA-256 fingerprint mismatch";
        }
    }

    private static async Task Deadline(Task work, int milliseconds, CancellationToken cancellation)
    {
        using (var timer = CancellationTokenSource.CreateLinkedTokenSource(cancellation)) {
            if (await Task.WhenAny(work, Task.Delay(milliseconds,timer.Token)).ConfigureAwait(false) != work)
                throw new TimeoutException("Connection timed out");
            timer.Cancel();
            await work.ConfigureAwait(false);
        }
    }

    private static async Task Pipe(Stream input, Stream output, CancellationToken cancel)
    {
        var block = new byte[32768];
        while (!cancel.IsCancellationRequested) {
            var read = input.ReadAsync(block, 0, block.Length, cancel);
            await Deadline(read, 120000, cancel).ConfigureAwait(false);
            int count = await read.ConfigureAwait(false);
            if (count == 0) return;
            await Deadline(output.WriteAsync(block,0,count,cancel),120000,cancel).ConfigureAwait(false);
        }
    }

    private async Task<TcpClient> Connect(CancellationToken cancel)
    {
        var elapsed = Stopwatch.StartNew();
        string stage = "DNS " + server;
        try {
            IPAddress literal;
            IPAddress[] addresses;
            if (IPAddress.TryParse(server,out literal)) {
                addresses = new[] { literal };
            } else {
                var lookup = Dns.GetHostAddressesAsync(server);
                await Deadline(lookup,7000,cancel).ConfigureAwait(false);
                addresses = await lookup.ConfigureAwait(false);
            }
            if (addresses.Length == 0) throw new SocketException((int)SocketError.HostNotFound);
            var clock = Stopwatch.StartNew();
            Exception last = null;
            for (int i = 0; i < addresses.Length; i++) {
                cancel.ThrowIfCancellationRequested();
                stage = "TCP " + new IPEndPoint(addresses[i],remotePort);
                int remaining = 15000 - (int)clock.ElapsedMilliseconds;
                if (remaining <= 0) throw new TimeoutException();
                int budget = addresses.Length == 1 ? remaining : Math.Max(1,remaining / (addresses.Length - i));
                TcpClient socket = null;
                try {
                    socket = new TcpClient(addresses[i].AddressFamily);
                    await Deadline(socket.ConnectAsync(addresses[i],remotePort),budget,cancel).ConfigureAwait(false);
                    lastConnectionFailure = null;
                    return socket;
                } catch (Exception error) {
                    last = error.GetBaseException();
                    if (socket != null) socket.Close();
                }
            }
            throw last;
        } catch (Exception error) {
            var cause = error.GetBaseException();
            var socketError = cause as SocketException;
            string reason = socketError != null
                ? socketError.SocketErrorCode.ToString() + " (Winsock " + socketError.NativeErrorCode + ")"
                : (cause is TimeoutException ? "DeadlineExceeded" : cause.GetType().Name);
            lastConnectionFailure = stage + ", " + elapsed.ElapsedMilliseconds + " ms, " + reason;
            throw;
        }
    }

    private async Task Forward(TcpClient local)
    {
        try {
            using (local)
            using (var cancel = CancellationTokenSource.CreateLinkedTokenSource(stopped.Token)) {
                try {
                    string certificateFailure = null;
                    using (var upstream = await Connect(cancel.Token).ConfigureAwait(false))
                    using (var tls = new SslStream(upstream.GetStream(),false,(sender,cert,chain,errors) => {
                        certificateFailure = CertificateFailure(cert);
                        return certificateFailure == null;
                    }))
                    using (var browser = local.GetStream()) {
                        try {
                            await Deadline(tls.AuthenticateAsClientAsync("paperdesk-team",null,SslProtocols.Tls12,false),
                                           10000,cancel.Token).ConfigureAwait(false);
                        } catch (Exception e) {
                            lastConnectionFailure = certificateFailure ?? ("TLS handshake failed (" + e.GetBaseException().GetType().Name + ")");
                            throw;
                        }
                        Task outgoing = Pipe(browser,tls,cancel.Token);
                        Task incoming = Pipe(tls,browser,cancel.Token);
                        Task first = await Task.WhenAny(outgoing,incoming).ConfigureAwait(false);
                        try {
                            await first.ConfigureAwait(false);
                            if (first == outgoing) await incoming.ConfigureAwait(false);
                        } catch (IOException) {} catch (TimeoutException) {} catch (OperationCanceledException) {}
                        cancel.Cancel();
                        upstream.Close();
                        local.Close();
                        try { await Task.WhenAll(outgoing,incoming).ConfigureAwait(false); } catch {}
                    }
                } catch (Exception) {
                    // Close this connection. The launcher's readiness check reports upstream connectivity or trust failures.
                }
            }
        } finally { slots.Release(); }
    }

    public async Task RunAsync()
    {
        while (!stopped.IsCancellationRequested) {
            TcpClient client;
            try { client = await listener.AcceptTcpClientAsync().ConfigureAwait(false); }
            catch (ObjectDisposedException) { if (stopped.IsCancellationRequested) return; throw; }
            catch (SocketException) { if (stopped.IsCancellationRequested) return; throw; }
            if (!slots.Wait(0)) { client.Close(); continue; }
            StartForward(client);
        }
    }

    private async void StartForward(TcpClient client)
    {
        try { await Forward(client).ConfigureAwait(false); } catch { client.Close(); }
    }
    public void Dispose() { stopped.Cancel(); listener.Stop(); }
}
