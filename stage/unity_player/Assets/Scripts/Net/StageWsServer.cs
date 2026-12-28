using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using Newtonsoft.Json.Linq;
using UnityEngine;

namespace YousaStage.Net
{
    /// <summary>
    /// Loopback-only RFC 6455 WebSocket server with mandatory constant-time hello_auth gate.
    /// </summary>
    public sealed class StageWsServer : IDisposable
    {
        private const string WsGuid = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
        private const int MaxHttpHeaderBytes = 16 * 1024;
        private const int MaxWsFrameBytes = 4 * 1024 * 1024;
        private const int AuthTimeoutMs = 5000;

        private const string ReadyJson =
            "{\"type\":\"ready\",\"version\":\"0.1.0\",\"capabilities\":[\"vrm0\",\"vrm1\",\"liltoon\",\"ulipsync\",\"spout\",\"lookdev\",\"outfit_ack\",\"set_viewport\"]}";

        private readonly int _port;
        private readonly string _expectedToken;
        private readonly object _activeLock = new object();

        private TcpListener _listener;
        private Thread _acceptThread;
        private volatile ClientSession _activeClient;
        private volatile bool _stopped;

        private readonly StageCommandQueue<JObject> _commands = new StageCommandQueue<JObject>();
        private long _sequence;
        internal event Action PictureSent;

        internal long ActiveGeneration
        {
            get { lock (_activeLock) return IsAuthenticated ? _activeClient.Generation : 0; }
        }

        // A reconnect cannot interleave between validation and side effects.
        internal bool DispatchNext(long generation, Action<JObject, float> handle)
        {
            lock (_activeLock)
            {
                if (generation == 0 || generation != ActiveGeneration ||
                    !_commands.TryDequeue(generation, out JObject cmd, out float peak)) return false;
                Monitor.PulseAll(_activeLock);
                handle(cmd, peak);
                return true;
            }
        }

        internal bool IfCurrent(long generation, Action apply)
        {
            lock (_activeLock)
            {
                if (generation == 0 || generation != ActiveGeneration) return false;
                apply();
                return true;
            }
        }

        public bool IsAuthenticated
        {
            get
            {
                ClientSession client = _activeClient;
                return client != null && client.IsOpen;
            }
        }

        public StageWsServer(int port, string expectedToken)
        {
            _port = port;
            _expectedToken = expectedToken ?? string.Empty;
        }

        public void Start()
        {
            if (_listener != null) return;
            _stopped = false;
            _listener = new TcpListener(IPAddress.Loopback, _port);
            _listener.Start();

            _acceptThread = new Thread(AcceptLoop)
            {
                IsBackground = true,
                Name = "YousaStage-WsAccept",
            };
            _acceptThread.Start();
            Debug.Log($"[StageWsServer] Listening on ws://127.0.0.1:{_port}/stage");
        }

        public bool SendText(string text)
        {
            ClientSession client = _activeClient;
            if (client == null || !client.IsOpen) return false;
            byte[] utf8 = Encoding.UTF8.GetBytes(text ?? string.Empty);
            return client.SendFrame(0x01, utf8, utf8.Length);
        }

        public bool SendBinary(long session, ref byte[] buffer, int length)
        {
            ClientSession client = _activeClient;
            return client != null && client.Generation == session && client.QueuePicture(ref buffer, length);
        }

        public void DiscardPendingFrame() => _activeClient?.DiscardPicture();

        public void Dispose()
        {
            if (_stopped) return;
            _stopped = true;

            try { _listener?.Stop(); } catch (Exception) { }
            _listener = null;

            ClientSession prev;
            lock (_activeLock)
            {
                _commands.Reset(0);
                prev = _activeClient;
                _activeClient = null;
            }
            prev?.CloseWithCode(1001, "Server shutting down");
        }

        private void AcceptLoop()
        {
            while (!_stopped)
            {
                TcpClient tcp = null;
                try
                {
                    tcp = _listener?.AcceptTcpClient();
                }
                catch (SocketException)
                {
                    if (_stopped) break;
                }
                catch (ObjectDisposedException)
                {
                    break;
                }
                catch (Exception ex)
                {
                    if (!_stopped)
                    {
                        Debug.LogWarning($"[StageWsServer] Accept error: {ex.Message}");
                    }
                }

                if (tcp == null) continue;

                var worker = new Thread(() => HandleConnection(tcp))
                {
                    IsBackground = true,
                    Name = "YousaStage-WsClient",
                };
                worker.Start();
            }
        }

        private void HandleConnection(TcpClient tcp)
        {
            ClientSession session = null;
            try
            {
                tcp.NoDelay = true;
                NetworkStream stream = tcp.GetStream();
                stream.ReadTimeout = AuthTimeoutMs;
                stream.WriteTimeout = 5000;

                if (!TryPerformHandshake(stream))
                {
                    return;
                }

                session = new ClientSession(tcp, stream);

                if (!WaitForValidHelloAuth(session))
                {
                    session.CloseWithCode(1008, "Authentication failed");
                    return;
                }

                // Auth succeeded: swap active client without touching old one before auth passes.
                ClientSession previous;
                lock (_activeLock)
                {
                    if (_stopped)
                    {
                        session.CloseWithCode(1001, "Server stopping");
                        return;
                    }
                    byte[] readyBytes = Encoding.UTF8.GetBytes(ReadyJson);
                    if (!session.SendFrame(0x01, readyBytes, readyBytes.Length)) return;
                    session.Generation = ++_sequence;
                    session.PictureSent = () => PictureSent?.Invoke();
                    _commands.Reset(session.Generation);
                    previous = _activeClient;
                    _activeClient = session;
                }

                previous?.CloseWithCode(1000, "Superseded by new authenticated session");

                stream.ReadTimeout = Timeout.Infinite;

                RunAuthenticatedReadLoop(session);
            }
            catch (Exception ex)
            {
                if (!_stopped)
                {
                    Debug.Log($"[StageWsServer] Client session ended: {ex.GetType().Name}");
                }
            }
            finally
            {
                if (session != null)
                {
                    lock (_activeLock)
                    {
                        if (ReferenceEquals(_activeClient, session))
                        {
                            _commands.Reset(0);
                            _activeClient = null;
                        }
                    }
                    session.FinishReading();
                }
                else
                {
                    try { tcp.Close(); } catch (Exception) { }
                }
            }
        }

        private static bool TryPerformHandshake(NetworkStream stream)
        {
            byte[] buf = new byte[MaxHttpHeaderBytes];
            int total = 0;
            int headerEnd = -1;

            while (total < MaxHttpHeaderBytes)
            {
                int read = stream.Read(buf, total, MaxHttpHeaderBytes - total);
                if (read <= 0) return false;
                total += read;

                headerEnd = FindHeaderTerminator(buf, total);
                if (headerEnd >= 0) break;
            }

            if (headerEnd < 0)
            {
                WriteHttp400(stream);
                return false;
            }

            string headerText = Encoding.ASCII.GetString(buf, 0, headerEnd);
            string[] lines = headerText.Split(new[] { "\r\n" }, StringSplitOptions.None);
            if (lines.Length == 0)
            {
                WriteHttp400(stream);
                return false;
            }

            string[] requestParts = lines[0].Split(' ');
            if (requestParts.Length < 2 || !string.Equals(requestParts[0], "GET", StringComparison.OrdinalIgnoreCase))
            {
                WriteHttp400(stream);
                return false;
            }

            string path = requestParts[1].Split('?')[0];
            if (!string.Equals(path, "/stage", StringComparison.Ordinal) &&
                !string.Equals(path, "/", StringComparison.Ordinal))
            {
                WriteHttp400(stream);
                return false;
            }

            bool hasUpgrade = false;
            bool hasConnectionUpgrade = false;
            string wsKey = null;

            for (int i = 1; i < lines.Length; i++)
            {
                int colon = lines[i].IndexOf(':');
                if (colon <= 0) continue;
                string name = lines[i].Substring(0, colon).Trim();
                string val = lines[i].Substring(colon + 1).Trim();

                if (string.Equals(name, "Upgrade", StringComparison.OrdinalIgnoreCase) &&
                    val.IndexOf("websocket", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    hasUpgrade = true;
                }
                else if (string.Equals(name, "Connection", StringComparison.OrdinalIgnoreCase) &&
                         val.IndexOf("upgrade", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    hasConnectionUpgrade = true;
                }
                else if (string.Equals(name, "Sec-WebSocket-Key", StringComparison.OrdinalIgnoreCase))
                {
                    wsKey = val;
                }
            }

            if (!hasUpgrade || !hasConnectionUpgrade || string.IsNullOrEmpty(wsKey))
            {
                WriteHttp400(stream);
                return false;
            }

            string acceptKey;
            using (SHA1 sha1 = SHA1.Create())
            {
                byte[] hash = sha1.ComputeHash(Encoding.ASCII.GetBytes(wsKey + WsGuid));
                acceptKey = Convert.ToBase64String(hash);
            }

            string response =
                "HTTP/1.1 101 Switching Protocols\r\n" +
                "Upgrade: websocket\r\n" +
                "Connection: Upgrade\r\n" +
                $"Sec-WebSocket-Accept: {acceptKey}\r\n\r\n";
            byte[] respBytes = Encoding.ASCII.GetBytes(response);
            stream.Write(respBytes, 0, respBytes.Length);
            stream.Flush();
            return true;
        }

        private static int FindHeaderTerminator(byte[] buf, int len)
        {
            for (int i = 0; i <= len - 4; i++)
            {
                if (buf[i] == 13 && buf[i + 1] == 10 && buf[i + 2] == 13 && buf[i + 3] == 10)
                {
                    return i;
                }
            }
            return -1;
        }

        private static void WriteHttp400(NetworkStream stream)
        {
            try
            {
                byte[] msg = Encoding.ASCII.GetBytes("HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n");
                stream.Write(msg, 0, msg.Length);
                stream.Flush();
            }
            catch (Exception)
            {
            }
        }

        private bool WaitForValidHelloAuth(ClientSession session)
        {
            if (!TryReadMessage(session, out byte opcode, out byte[] payload))
            {
                return false;
            }
            if (opcode != 0x01 || payload == null)
            {
                return false;
            }

            try
            {
                string json = Encoding.UTF8.GetString(payload);
                JObject obj = JObject.Parse(json);
                string type = obj.Value<string>("type");
                if (!string.Equals(type, "hello_auth", StringComparison.Ordinal))
                {
                    return false;
                }

                string token = obj.Value<string>("token") ?? string.Empty;
                return !string.IsNullOrEmpty(_expectedToken) && ConstantTimeEquals(token, _expectedToken);
            }
            catch (Exception)
            {
                return false;
            }
        }

        private void RunAuthenticatedReadLoop(ClientSession session)
        {
            while (!_stopped && session.IsOpen)
            {
                if (!TryReadMessage(session, out byte opcode, out byte[] payload))
                {
                    break;
                }

                if (opcode == 0x01 && payload != null)
                {
                    string text = Encoding.UTF8.GetString(payload);
                    JObject cmd;
                    try { cmd = JObject.Parse(text); }
                    catch (Newtonsoft.Json.JsonException)
                    {
                        session.CloseWithCode(1007, "Invalid command JSON");
                        return;
                    }
                    string type = cmd.Value<string>("type");
                    float blink = 0f;
                    if (cmd["semantic_weights"] is JObject weights && weights["blink"] is JValue value &&
                        (value.Type == JTokenType.Float || value.Type == JTokenType.Integer))
                    {
                        double sample = value.Value<double>();
                        if (sample > 0 && !double.IsInfinity(sample)) blink = (float)Math.Min(sample, 1d);
                    }
                    // Pause socket reads until the main thread frees control capacity.
                    // Retry this exact command, unless its session has been retired.
                    lock (_activeLock)
                    {
                        while (!_stopped && session.IsOpen && ReferenceEquals(session, _activeClient))
                        {
                            if (_commands.TryEnqueue(session.Generation, type, cmd, payload.Length, blink)) break;
                            Monitor.Wait(_activeLock, 100);
                        }
                        if (!ReferenceEquals(session, _activeClient)) return;
                    }
                }
            }
        }

        private bool TryReadMessage(ClientSession session, out byte messageOpcode, out byte[] messagePayload)
        {
            messageOpcode = 0;
            messagePayload = null;

            List<byte> fragBuffer = null;
            byte fragOpcode = 0;

            while (!_stopped && session.IsOpen)
            {
                if (!TryReadSingleFrame(session, out bool fin, out byte opcode, out byte[] payload))
                {
                    return false;
                }

                // Control frames (0x8..0xA) can be interleaved inside fragmented messages.
                if (opcode == 0x08)
                {
                    session.CloseWithCode(1000, "Client closed");
                    return false;
                }
                if (opcode == 0x09)
                {
                    // Immediately echo Ping payload back as Pong (0xA).
                    session.SendFrame(0x0A, payload, payload.Length);
                    continue;
                }
                if (opcode == 0x0A)
                {
                    continue;
                }

                if (opcode == 0x00)
                {
                    if (fragBuffer == null)
                    {
                        session.CloseWithCode(1002, "Unexpected continuation frame");
                        return false;
                    }
                    if (fragBuffer.Count + payload.Length > MaxWsFrameBytes)
                    {
                        session.CloseWithCode(1009, "Message too big");
                        return false;
                    }
                    fragBuffer.AddRange(payload);
                    if (fin)
                    {
                        messageOpcode = fragOpcode;
                        messagePayload = fragBuffer.ToArray();
                        return true;
                    }
                }
                else if (opcode == 0x01 || opcode == 0x02)
                {
                    if (fragBuffer != null)
                    {
                        session.CloseWithCode(1002, "Interleaved data frame");
                        return false;
                    }
                    if (fin)
                    {
                        messageOpcode = opcode;
                        messagePayload = payload;
                        return true;
                    }
                    fragOpcode = opcode;
                    fragBuffer = new List<byte>(payload.Length);
                    fragBuffer.AddRange(payload);
                }
                else
                {
                    session.CloseWithCode(1002, "Unsupported opcode");
                    return false;
                }
            }

            return false;
        }

        private static bool TryReadSingleFrame(ClientSession session, out bool fin, out byte opcode, out byte[] payload)
        {
            fin = false;
            opcode = 0;
            payload = Array.Empty<byte>();

            byte[] hdr = new byte[2];
            if (!ReadExact(session.Stream, hdr, 0, 2))
            {
                return false;
            }

            fin = (hdr[0] & 0x80) != 0;
            opcode = (byte)(hdr[0] & 0x0f);
            bool masked = (hdr[1] & 0x80) != 0;
            if (!masked)
            {
                session.CloseWithCode(1002, "Client frames must be masked");
                return false;
            }

            ulong len = (ulong)(hdr[1] & 0x7f);
            if (len == 126)
            {
                byte[] ext = new byte[2];
                if (!ReadExact(session.Stream, ext, 0, 2)) return false;
                len = (ulong)((ext[0] << 8) | ext[1]);
            }
            else if (len == 127)
            {
                byte[] ext = new byte[8];
                if (!ReadExact(session.Stream, ext, 0, 8)) return false;
                len = 0;
                for (int i = 0; i < 8; i++)
                {
                    len = (len << 8) | ext[i];
                }
            }

            if (len > MaxWsFrameBytes)
            {
                session.CloseWithCode(1009, "Frame exceeds 4 MiB limit");
                return false;
            }

            byte[] maskKey = new byte[4];
            if (!ReadExact(session.Stream, maskKey, 0, 4))
            {
                return false;
            }

            int payloadLen = (int)len;
            payload = payloadLen == 0 ? Array.Empty<byte>() : new byte[payloadLen];
            if (payloadLen > 0)
            {
                if (!ReadExact(session.Stream, payload, 0, payloadLen))
                {
                    return false;
                }
                for (int i = 0; i < payloadLen; i++)
                {
                    payload[i] ^= maskKey[i & 3];
                }
            }

            return true;
        }

        private static bool ReadExact(Stream stream, byte[] buffer, int offset, int count)
        {
            int total = 0;
            while (total < count)
            {
                int read = stream.Read(buffer, offset + total, count - total);
                if (read <= 0) return false;
                total += read;
            }
            return true;
        }

        private static bool ConstantTimeEquals(string a, string b)
        {
            byte[] ba = Encoding.UTF8.GetBytes(a ?? string.Empty);
            byte[] bb = Encoding.UTF8.GetBytes(b ?? string.Empty);
            int maxLen = Math.Max(ba.Length, bb.Length);
            int diff = ba.Length ^ bb.Length;
            for (int i = 0; i < maxLen; i++)
            {
                byte va = i < ba.Length ? ba[i] : (byte)0;
                byte vb = i < bb.Length ? bb[i] : (byte)0;
                diff |= va ^ vb;
            }
            return diff == 0;
        }

        private sealed class ClientSession
        {
            private readonly TcpClient _tcp;
            private const int MaxControls = 128;
            private const int MaxControlBytes = 8 * 1024 * 1024;
            private readonly object _sendLock = new object();
            private readonly Queue<Packet> _controls = new Queue<Packet>();
            private readonly byte[] _headerScratch = new byte[10];
            private int _queuedBytes;
            private Packet _picture;
            private byte[] _spare;
            private volatile bool _closing;
            private volatile bool _closed;

            private struct Packet
            {
                public byte Opcode;
                public byte[] Data;
                public int Length;
            }

            public long Generation { get; set; }
            public Action PictureSent { get; set; }
            public NetworkStream Stream { get; }
            public bool IsOpen => !_closing && !_closed;

            public ClientSession(TcpClient tcp, NetworkStream stream)
            {
                _tcp = tcp;
                Stream = stream;
                new Thread(WriteLoop) { IsBackground = true, Name = "YousaStage-WsWriter" }.Start();
            }

            // Text and protocol payloads are immutable once enqueued. Never drop
            // an acknowledgement silently: retire a peer that exhausts the budget.
            public bool SendFrame(byte opcode, byte[] data, int length)
            {
                lock (_sendLock)
                {
                    if (!IsOpen) return false;
                    if (_controls.Count >= MaxControls || length > MaxControlBytes - _queuedBytes)
                    {
                        CloseWithCode(1013, "Control queue full");
                        return false;
                    }
                    _controls.Enqueue(new Packet { Opcode = opcode, Data = data, Length = length });
                    _queuedBytes += length;
                    Monitor.Pulse(_sendLock);
                    return true;
                }
            }

            // Transfer ownership instead of copying multi-megabyte frames. Only a
            // superseded or fully written buffer can return to the QOI encoder.
            public bool QueuePicture(ref byte[] buffer, int length)
            {
                if (buffer == null || length <= 0 || length > buffer.Length) return false;
                lock (_sendLock)
                {
                    if (!IsOpen) return false;
                    byte[] reusable = _picture.Data ?? _spare;
                    if (_picture.Data == null) _spare = null;
                    _picture = new Packet { Opcode = 0x02, Data = buffer, Length = length };
                    buffer = reusable;
                    Monitor.Pulse(_sendLock);
                    return true;
                }
            }

            public void DiscardPicture()
            {
                lock (_sendLock)
                {
                    if (_picture.Data != null) _spare = _picture.Data;
                    _picture = default;
                }
            }

            private void WriteLoop()
            {
                try
                {
                    while (true)
                    {
                        Packet packet;
                        lock (_sendLock)
                        {
                            while (!_closed && _controls.Count == 0 && _picture.Data == null)
                                Monitor.Wait(_sendLock);
                            if (_closed) return;
                            if (_controls.Count != 0)
                            {
                                packet = _controls.Dequeue();
                                _queuedBytes -= packet.Length;
                            }
                            else
                            {
                                packet = _picture;
                                _picture = default;
                            }
                        }
                        WriteFrame(packet.Opcode, packet.Data, packet.Length);
                        if (packet.Opcode == 0x08) return;
                        if (packet.Opcode == 0x02)
                        {
                            lock (_sendLock) _spare = packet.Data;
                            PictureSent?.Invoke();
                        }
                    }
                }
                catch (Exception) { /* Socket closed, timed out, or disconnected. */ }
                finally
                {
                    _closed = true;
                    try { _tcp.Close(); } catch (Exception) { }
                }
            }

            private void WriteFrame(byte opcode, byte[] data, int length)
            {
                int hdrLen;
                _headerScratch[0] = (byte)(0x80 | (opcode & 0x0f));
                if (length <= 125)
                {
                    _headerScratch[1] = (byte)length;
                    hdrLen = 2;
                }
                else if (length <= 65535)
                {
                    _headerScratch[1] = 126;
                    _headerScratch[2] = (byte)(length >> 8);
                    _headerScratch[3] = (byte)length;
                    hdrLen = 4;
                }
                else
                {
                    _headerScratch[1] = 127;
                    ulong ulen = (ulong)length;
                    for (int i = 0; i < 8; i++)
                    {
                        _headerScratch[2 + i] = (byte)(ulen >> (56 - (i * 8)));
                    }
                    hdrLen = 10;
                }

                Stream.Write(_headerScratch, 0, hdrLen);
                if (length > 0 && data != null)
                {
                    Stream.Write(data, 0, length);
                }
                Stream.Flush();
            }

            public void CloseWithCode(ushort code, string reason)
            {
                lock (_sendLock)
                {
                    if (!IsOpen) return;
                    _closing = true;
                    byte[] reasonBytes = Encoding.UTF8.GetBytes(reason ?? string.Empty);
                    byte[] payload = new byte[Math.Min(125, 2 + reasonBytes.Length)];
                    payload[0] = (byte)(code >> 8);
                    payload[1] = (byte)code;
                    Buffer.BlockCopy(reasonBytes, 0, payload, 2, payload.Length - 2);
                    _picture = default;
                    _controls.Clear();
                    _queuedBytes = payload.Length;
                    _controls.Enqueue(new Packet { Opcode = 0x08, Data = payload, Length = payload.Length });
                    Monitor.Pulse(_sendLock);
                }
            }

            public void FinishReading()
            {
                lock (_sendLock)
                {
                    if (_closing) return; // Writer will send the close frame, then dispose the socket.
                    _closed = true;
                    Monitor.Pulse(_sendLock);
                }
                try { _tcp.Close(); } catch (Exception) { }
            }
        }
    }
}
