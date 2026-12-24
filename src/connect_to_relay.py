"""Make the browser's proxy tunnels go to an IP instead of a hostname.

Behind an HTTP proxy Chrome never resolves a host itself: it sends
``CONNECT host:443`` and the proxy resolves it. Some proxies refuse a destination
by name (DECODO refuses .gov hosts) but tunnel to its IP. This relay listens on
localhost, rewrites ``CONNECT host:port`` to ``CONNECT ip:port`` and forwards it,
with the credentials, to the upstream proxy. TLS still runs end to end inside the
tunnel, so SNI and the Host header keep the hostname and the site answers normally.

``proxy.connectTo`` in a /v1 request:
    "auto"                              every host, by the IP it resolves to here
    {"host": "1.2.3.4", "h2": "auto"}   only these hosts; any other goes by name
"""
import base64
import logging
import socket
import socketserver
import threading
import urllib.parse

_HEAD_LIMIT = 64 * 1024


def _read_head(sock: socket.socket) -> tuple[bytes, bytes]:
    """The bytes up to and including the blank line, and whatever came after them."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("connection closed before the end of the headers")
        buf += chunk
        if len(buf) > _HEAD_LIMIT:
            raise ConnectionError("headers too long")
    head, rest = buf.split(b"\r\n\r\n", 1)
    return head + b"\r\n\r\n", rest


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _validate_connect_to(spec) -> None:
    if spec == "auto":
        return
    if not isinstance(spec, dict) or not spec:
        raise Exception("proxy.connectTo must be \"auto\" or an object of host: IP or \"auto\"")
    for host, ip in spec.items():
        if not isinstance(host, str) or not isinstance(ip, str):
            raise Exception("proxy.connectTo must map host names to an IP or \"auto\"")
        if ip != "auto":
            try:
                socket.inet_pton(socket.AF_INET6 if ":" in ip else socket.AF_INET, ip)
            except OSError:
                raise Exception("proxy.connectTo: %r is not an IP address" % ip)


def _ipv4(host: str) -> str | None:
    """The host's IPv4, else its nearest parent domain's: a proxy without IPv6 cannot reach an
    IPv6-only host (Cloudflare's brunhild.challenges.cloudflare.com, 503 from DECODO on Missouri
    12-23), and a CDN edge serves any of its hosts by SNI. Docker's DNS may not answer AAAA, so
    no IPv4 is taken as IPv6-only. None: the proxy may resolve it itself."""
    try:
        return socket.gethostbyname(host)
    except OSError:
        pass
    labels = host.split(".")
    for i in range(1, len(labels) - 1):
        try:
            return socket.gethostbyname(".".join(labels[i:]))
        except OSError:
            continue
    return None


class ConnectToRelay:
    def __init__(self, proxy: dict):
        spec = proxy.get("connectTo")
        _validate_connect_to(spec)
        parsed = urllib.parse.urlparse(proxy["url"])
        if parsed.scheme not in ("http", "https", ""):
            raise Exception("proxy.connectTo works only with an HTTP proxy, not %s" % parsed.scheme)
        self.upstream = (parsed.hostname, parsed.port or 80)
        self.connect_to = spec
        self.auth_header = b""
        username = proxy.get("username") or parsed.username
        password = proxy.get("password") or parsed.password
        if username:
            token = base64.b64encode(("%s:%s" % (urllib.parse.unquote(username),
                                                 urllib.parse.unquote(password or ""))).encode()).decode()
            self.auth_header = ("Proxy-Authorization: Basic %s\r\n" % token).encode()
        self._ips = {}
        self._ips_lock = threading.Lock()

        relay = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                relay._handle(self.request)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        logging.debug("connectTo relay %s -> %s:%s", self.url, *self.upstream)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _target_ip(self, host: str) -> str | None:
        ip = self.connect_to.get(host) if isinstance(self.connect_to, dict) else "auto"
        if ip != "auto":
            return ip
        with self._ips_lock:
            if host not in self._ips:
                self._ips[host] = _ipv4(host)
            return self._ips[host]

    def _handle(self, client: socket.socket) -> None:
        upstream = None
        try:
            head, rest = _read_head(client)
            first_line, headers = head.split(b"\r\n", 1)
            method, target, version = first_line.decode("latin-1").split(" ", 2)
            if method.upper() == "CONNECT":
                host, _, port = target.rpartition(":")
                host = host.strip("[]")
                ip = self._target_ip(host)
                if ip is not None:
                    target = "%s:%s" % ("[%s]" % ip if ":" in ip else ip, port)
                    logging.debug("connectTo relay: CONNECT %s:%s as %s", host, port, target)
            upstream = socket.create_connection(self.upstream, timeout=30)
            upstream.settimeout(None)
            first = ("%s %s %s\r\n" % (method, target, version)).encode("latin-1")
            if method.upper() == "CONNECT":
                upstream.sendall(first + b"Host: " + target.encode() + b"\r\n" + self.auth_header + b"\r\n")
                reply, extra = _read_head(upstream)
                client.sendall(reply + extra)
                status = reply.split(b"\r\n", 1)[0]
                if b" 200 " not in status + b" ":
                    logging.info("connectTo relay: proxy refused CONNECT %s: %s",
                                 target, status.decode("latin-1"))
                    return
                if rest:
                    upstream.sendall(rest)
            else:
                upstream.sendall(first + self.auth_header + headers + rest)
            t = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
            t.start()
            _pipe(client, upstream)
            t.join()
        except Exception as e:
            logging.debug("connectTo relay: %s", e)
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
