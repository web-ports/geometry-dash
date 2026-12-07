#!/usr/bin/env python3
from __future__ import annotations
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import http.client
import re
import json
import os
import select
import socket
import ssl
import struct
import threading
import time

ALLOWED_HOSTS = {
    "api.geode-sdk.org", "geode-sdk.org", "github.com", "api.github.com", "prevter.github.io",
    "levelthumbs.prevter.me",
    "cloudflare.com", "cloudflare-dns.com", "dns.google", "www.boomlings.com",
    "audio.ngfiles.com", "geometrydashfiles.b-cdn.net", "www.newgrounds.com",
    "git.eclipse.menu", "gitlab.com",
    "api.songfilehub.com", "bucket.gdmobilewrlist.com",
}
ALLOWED_SUFFIXES = (".geode-sdk.org", ".githubusercontent.com", ".globed.dev")
ALLOWED_HOSTS.add("globed.dev")
DNS_SERVERS = {"1.1.1.1", "1.0.0.1", "8.8.8.8", "8.8.4.4", "127.0.0.1"}
MAX_MESSAGE = 4 << 20
GLOBED_MIN_PORT = 1024
GLOBED_TRUST_SECONDS = 6 * 3600

class RelayError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)

def allowed_host(name):
    name = name.rstrip(".").lower()
    return name in ALLOWED_HOSTS or any(name.endswith(suffix) for suffix in ALLOWED_SUFFIXES)

PROXY_NAME = re.compile(r"(?=.{4,253}$)(?!-)[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63})+")
INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".intranet", ".lan", ".home", ".corp", ".arpa", ".test", ".invalid")

def public_name(name):
    name = name.rstrip(".").lower()
    if not PROXY_NAME.fullmatch(name) or name.endswith(INTERNAL_SUFFIXES) or name == "localhost":
        return False
    try:
        ipaddress.ip_address(name); return False
    except ValueError:
        pass
    return any(ch.isalpha() for ch in name.rsplit(".", 1)[1])

def any_public_host_default():
    return os.environ.get("GD_RELAY_ALLOWLIST_ONLY", "").strip() not in ("1", "true", "yes")
PROXY_HEALTH = "/__gd-port-server"

def fetch_proxy_identity(host, address, timeout=5):
    CRLF = "\r\n"
    request = CRLF.join([f"GET {PROXY_HEALTH} HTTP/1.1", f"Host: {host}", "Accept: application/json",
                         "Connection: close", "", ""])
    context = ssl.create_default_context()
    with socket.create_connection((address, 443), timeout=timeout) as raw:
        with context.wrap_socket(raw, server_hostname=host) as stream:
            stream.sendall(request.encode("ascii"))
            data = bytearray()
            while len(data) <= 65536:
                chunk = stream.recv(8192)
                if not chunk: break
                data.extend(chunk)
    if len(data) > 65536:
        raise OSError("gd-port-server health response is too large")
    head, _, body = bytes(data).partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = lines[0].split() if lines else []
    if len(status) < 2 or status[1] != "200":
        raise OSError("Not a gd-port-server health response")
    if any(line.lower().startswith("transfer-encoding:") and "chunked" in line.lower() for line in lines[1:]):
        decoded, rest = bytearray(), body
        while rest:
            size_text, _, rest = rest.partition(b"\r\n")
            size = int(size_text.split(b";")[0].strip() or b"0", 16)
            if size == 0: break
            decoded.extend(rest[:size]); rest = rest[size + 2:]
        body = bytes(decoded)
    return json.loads(body.decode("utf-8"))

def tls_server_name(data):
    handshake = bytearray()
    offset = 0
    while offset + 5 <= len(data):
        kind, major, minor, size = struct.unpack_from("!BBBH", data, offset)
        if kind != 22 or major != 3 or size > 18432:
            raise RelayError(403, "Only TLS ClientHello traffic is accepted")
        if offset + 5 + size > len(data):
            return None
        handshake.extend(data[offset + 5:offset + 5 + size])
        offset += 5 + size
        if len(handshake) >= 4:
            if handshake[0] != 1:
                raise RelayError(403, "Expected TLS ClientHello")
            length = int.from_bytes(handshake[1:4], "big")
            if length > 65536:
                raise RelayError(413, "TLS ClientHello is too large")
            if len(handshake) >= length + 4:
                break
    else:
        return None
    if len(handshake) < length + 4:
        return None
    body = bytes(handshake[4:length + 4])
    try:
        cursor = 34
        cursor += 1 + body[cursor]
        size = int.from_bytes(body[cursor:cursor + 2], "big"); cursor += 2 + size
        cursor += 1 + body[cursor]
        end = cursor + 2 + int.from_bytes(body[cursor:cursor + 2], "big"); cursor += 2
        if end > len(body):
            raise ValueError("bad extensions")
        while cursor + 4 <= end:
            kind, size = struct.unpack_from("!HH", body, cursor); cursor += 4
            extension = body[cursor:cursor + size]; cursor += size
            if kind == 0:
                position = 2
                while position + 3 <= len(extension):
                    name_type, size = struct.unpack_from("!BH", extension, position); position += 3
                    name = extension[position:position + size]; position += size
                    if name_type == 0:
                        return name.decode("ascii").rstrip(".").lower()
    except (IndexError, ValueError, UnicodeError, struct.error):
        raise RelayError(400, "Malformed TLS ClientHello") from None
    raise RelayError(403, "TLS SNI is required")

def dns_question(packet):
    if len(packet) < 12 or struct.unpack_from("!H", packet, 4)[0] != 1:
        raise RelayError(400, "One DNS question is required")
    cursor, parts = 12, []
    while cursor < len(packet):
        size = packet[cursor]; cursor += 1
        if size == 0:
            break
        if size > 63 or cursor + size > len(packet):
            raise RelayError(400, "Malformed DNS name")
        parts.append(packet[cursor:cursor + size].decode("ascii")); cursor += size
    if cursor + 4 > len(packet):
        raise RelayError(400, "Truncated DNS question")
    kind, cls = struct.unpack_from("!HH", packet, cursor)
    return ".".join(parts).lower(), kind, cls, packet[12:cursor + 4]

class Session:
    def __init__(self, host, protocol, port):
        self.host, self.protocol, self.port = host, protocol, port
        self.socket = None
        self.pending = bytearray()
        self.output = bytearray()
        self.eof = False
        self.lock = threading.Lock()
        self.touched = time.monotonic()

    def close(self):
        if self.socket:
            self.socket.close()
        self.eof = True

class ModNetworkRelay:
    def __init__(self, resolver=None, connector=None, datagram_connector=None, srv_resolver=None, proxy_identity=None,
                 any_public_host=None):
        self.any_public_host = any_public_host_default() if any_public_host is None else any_public_host
        self.sessions = {}
        self.closed = {}
        self.proxy_identity = proxy_identity or fetch_proxy_identity
        self.proxy_hosts = {}
        self.lock = threading.Lock()
        self.resolver = resolver or self._resolve
        self.connector = connector or socket.create_connection
        self.datagram_connector = datagram_connector or self._connect_datagram
        self.srv_resolver = srv_resolver or self._resolve_srv
        self.globed_addresses = {}
        self.dns_log = None

    @staticmethod
    def _connect_datagram(address, timeout):
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            peer.settimeout(timeout); peer.connect(address)
            return peer
        except BaseException:
            peer.close(); raise

    @staticmethod
    def _resolve_srv(packet):
        connection = http.client.HTTPSConnection('cloudflare-dns.com', timeout=5)
        try:
            connection.request('POST', '/dns-query', packet, {'Content-Type':'application/dns-message', 'Accept':'application/dns-message'})
            response = connection.getresponse(); data = response.read(65537)
            if response.status != 200 or len(data) > 65536:
                raise OSError('SRV DNS upstream failed')
            return data
        finally:
            connection.close()

    @staticmethod
    def _resolve(host):
        return sorted({item[4][0] for item in socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)})

    def verified_proxy(self, host):
        name = host.rstrip(".").lower()
        if not PROXY_NAME.fullmatch(name):
            return False
        try:
            ipaddress.ip_address(name); return False
        except ValueError:
            pass
        now = time.monotonic()
        with self.lock:
            cached = self.proxy_hosts.get(name)
            if cached and cached[1] > now:
                return cached[0]
        verdict = False
        try:
            addresses = self.resolver(name)
            if addresses and all(ipaddress.ip_address(address).is_global for address in addresses):
                identity = self.proxy_identity(name, addresses[0])
                verdict = isinstance(identity, dict) and identity.get("service") == "gd-port-server"
        except (OSError, ValueError, UnicodeError):
            verdict = False
        with self.lock:
            if len(self.proxy_hosts) >= 64:
                for old in sorted(self.proxy_hosts, key=lambda key: self.proxy_hosts[key][1])[:16]:
                    self.proxy_hosts.pop(old)
            self.proxy_hosts[name] = (verdict, now + (600 if verdict else 60))
        return verdict

    def allowed(self, host):
        if allowed_host(host): return True
        return public_name(host) if self.any_public_host else self.verified_proxy(host)

    def public_addresses(self, host):
        if not self.allowed(host):
            raise RelayError(403, "Destination hostname is outside the mod service scope")
        addresses = self.resolver(host)
        if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
            raise RelayError(403, "Private, loopback and non-public destinations are not allowed")
        if host.rstrip('.').lower() == 'globed.dev' or host.rstrip('.').lower().endswith('.globed.dev'):
            with self.lock:
                for address in addresses: self.globed_addresses[address] = time.monotonic() + GLOBED_TRUST_SECONDS
        return addresses

    def dns_response(self, packet):
        name, kind, cls, question = dns_question(packet)
        try:
            return self._dns_answer(packet, name, kind, cls, question)
        finally:
            if self.dns_log: self.dns_log(name, kind)

    def _dns_answer(self, packet, name, kind, cls, question):
        addresses, code = [], 0
        if not self.allowed(name):
            code = 3
        elif cls == 1 and kind == 33 and name == '_qunet._udp.globed.dev':
            try:
                response = self.srv_resolver(packet)
                if (len(response) < 12 or response[:2] != packet[:2]
                        or not response[2] & 0x80 or response[2] & 2
                        or dns_question(response)[:3] != (name, kind, cls)):
                    raise OSError('Invalid upstream SRV response')
                return response
            except (OSError, RelayError):
                code = 2
        elif cls == 1 and kind == 1:
            try:
                addresses = self.public_addresses(name)
            except OSError:
                code = 2
        header = packet[:2] + struct.pack("!HHHHH", 0x8180 | code, 1, len(addresses), 0, 0)
        answers = b"".join(b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(address) for address in addresses)
        return header + question + answers

    def _prune_sessions(self, now):
        for old, session in list(self.sessions.items()):
            idle = now - session.touched
            if session.eof or idle > 60 or (session.port == 53 and idle > 10):
                self.sessions.pop(old).close()
                if session.eof: self.closed[old] = now
        for old in [key for key, when in self.closed.items() if now - when > 120]:
            del self.closed[old]
        while len(self.closed) > 1024:
            del self.closed[next(iter(self.closed))]

    def _get_session(self, host, protocol, port, identifier):
        key = (host, protocol, port, identifier)
        with self.lock:
            now = time.monotonic()
            self._prune_sessions(now)
            if key in self.closed:
                raise RelayError(410, "Session closed")
            if key not in self.sessions:
                streams = sum(1 for session in self.sessions.values() if session.port != 53)
                if (port != 53 and streams >= MAX_STREAMS) or len(self.sessions) >= MAX_SESSIONS:
                    raise RelayError(429, "Too many active mod networking sessions")
                self.sessions[key] = Session(host, protocol, port)
            return self.sessions[key]

    def exchange(self, destination, port, data):
        if len(data) > MAX_MESSAGE:
            raise RelayError(413, "Relay message is too large")
        match = re.fullmatch(r"([^#]+)#raw\.(tcp|udp)\.(\d+)\.(\d+)", destination)
        if not match:
            raise RelayError(400, "A raw Geode networking session is required")
        host, protocol, encoded_port, identifier = match.groups()
        if int(encoded_port) == port and (port == 5340 or GLOBED_MIN_PORT <= port <= 65535):
            return self._globed_exchange(host, protocol, port, identifier, data)
        if int(encoded_port) != port or not (port == 443 and protocol == "tcp" or port == 53 and host in DNS_SERVERS):
            raise RelayError(403, "Only mod TLS and DNS sessions are allowed")
        session = self._get_session(host, protocol, port, identifier)
        with session.lock:
            session.touched = time.monotonic()
            if session.eof:
                raise RelayError(410, "Session closed")
            session.pending.extend(data)
            if port == 53:
                while len(session.pending) >= 2:
                    size = int.from_bytes(session.pending[:2], "big")
                    if len(session.pending) < size + 2:
                        break
                    request = bytes(session.pending[2:size + 2]); del session.pending[:size + 2]
                    response = self.dns_response(request)
                    session.output.extend(len(response).to_bytes(2, "big") + response)
                output = bytes(session.output); session.output.clear(); return output
            if session.socket is None:
                if not session.pending:
                    return b""
                try:
                    server_name = tls_server_name(session.pending)
                except RelayError:
                    session.pending.clear(); session.close(); raise
                if server_name is None:
                    if len(session.pending) > 65536:
                        raise RelayError(413, "TLS first flight is too large")
                    return b""
                addresses = self.public_addresses(server_name)
                try:
                    address = str(ipaddress.ip_address(host))
                except ValueError:
                    if host.rstrip(".").lower() != server_name:
                        raise RelayError(403, "TLS SNI differs from the requested destination")
                    address = addresses[0]
                if address not in addresses:
                    raise RelayError(403, "Destination IP does not belong to the TLS hostname")
                session.socket = self.connector((address, 443), timeout=10)
                session.socket.setblocking(False)
            try:
                while session.pending:
                    try:
                        sent = session.socket.send(session.pending)
                        if not sent:
                            raise OSError("TLS socket stopped accepting data")
                        del session.pending[:sent]
                    except BlockingIOError:
                        break
                ready, _, _ = select.select([session.socket], [], [], 0.035)
                while ready and len(session.output) < MAX_MESSAGE:
                    part = session.socket.recv(65536)
                    if not part:
                        session.close(); break
                    session.output.extend(part)
                    ready, _, _ = select.select([session.socket], [], [], 0)
            except OSError:
                session.close()
                raise RelayError(502, "Upstream TLS transport failed") from None
            output = bytes(session.output); session.output.clear()
            if session.eof and not output:
                raise RelayError(410, "Session closed")
            return output

    def _globed_exchange(self, host, protocol, port, identifier, data):
        try:
            address = str(ipaddress.ip_address(host))
        except ValueError:
            if not (host.rstrip('.').lower() == 'globed.dev' or host.rstrip('.').lower().endswith('.globed.dev')):
                raise RelayError(403, 'Globed transport requires a Globed hostname')
            address = self.public_addresses(host)[0]
        if not ipaddress.ip_address(address).is_global:
            raise RelayError(403, 'Globed transport requires a public destination')
        with self.lock:
            if (host, protocol, port, identifier) in self.closed:
                raise RelayError(410, 'Session closed')
            existing = self.sessions.get((host, protocol, port, identifier))
            now = time.monotonic()
            authorized = (self.globed_addresses.get(address, 0) > now
                          or existing is not None and existing.socket is not None and not existing.eof)
            if authorized:
                self.globed_addresses[address] = now + GLOBED_TRUST_SECONDS
                while len(self.globed_addresses) > 4096:
                    del self.globed_addresses[next(iter(self.globed_addresses))]
        if not authorized:
            raise RelayError(403, 'Globed destination must match a recent Globed DNS lookup')
        session = self._get_session(host, protocol, port, identifier)
        with session.lock:
            session.touched = time.monotonic()
            if session.eof: raise RelayError(410, 'Session closed')
            if len(session.pending) + len(data) > MAX_MESSAGE:
                raise RelayError(413, 'Globed send queue is full')
            session.pending.extend(data)
            if session.socket is None:
                connector = self.datagram_connector if protocol == 'udp' else self.connector
                try:
                    session.socket = connector((address, port), timeout=5)
                    session.socket.setblocking(False)
                except OSError:
                    session.close(); raise RelayError(502, 'Globed connection failed') from None
            try:
                while session.pending:
                    try:
                        if protocol == 'udp':
                            if len(session.pending) < 2: break
                            size = int.from_bytes(session.pending[:2], 'big')
                            if len(session.pending) < size + 2: break
                            sent = session.socket.send(session.pending[2:2 + size])
                            if sent != size: raise OSError('Partial UDP datagram')
                            del session.pending[:size + 2]
                        else:
                            sent = session.socket.send(session.pending)
                            if not sent: raise OSError('TCP send stopped')
                            del session.pending[:sent]
                    except BlockingIOError: break
                ready, _, _ = select.select([session.socket], [], [], 0.035)
                while ready and len(session.output) + 65537 <= MAX_MESSAGE:
                    part = session.socket.recv(65535 if protocol == 'udp' else 65536)
                    if protocol == 'udp': session.output.extend(len(part).to_bytes(2, 'big') + part)
                    elif not part:
                        session.close(); break
                    else: session.output.extend(part)
                    ready, _, _ = select.select([session.socket], [], [], 0)
            except OSError:
                session.close(); raise RelayError(502, 'Globed transport failed') from None
            output = bytes(session.output); session.output.clear()
            if session.eof and not output: raise RelayError(410, 'Session closed')
            return output

    def close(self):
        for session in self.sessions.values():
            session.close()
        self.sessions.clear()


MAX_STREAMS = 64
MAX_SESSIONS = 256


class RelayHandler(BaseHTTPRequestHandler):
    server_version = 'GDRelay/1'

    def log_message(self, format, *args):
        if self.server.verbose:
            super().log_message(format, *args)

    def origin_allowed(self, origin):
        return '*' in self.server.origins or origin.rstrip('/') in self.server.origins

    def cors(self):
        origin = self.headers.get('Origin')
        if origin and self.origin_allowed(origin):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')

    def reply(self, status, body, kind='application/json'):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        self.cors()
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        origin = self.headers.get('Origin')
        if not origin or not self.origin_allowed(origin):
            return self.reply(403, {'error': 'This page is not allowed to use this relay'})
        self.send_response(204)
        self.cors()
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type, X-Mod-Filename, X-Vnet-Host, X-Vnet-Port')
        self.send_header('Access-Control-Max-Age', '600')
        if self.headers.get('Access-Control-Request-Private-Network') == 'true':
            self.send_header('Access-Control-Allow-Private-Network', 'true')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/mods/status':
            return self.reply(200, {'worker_running': False, 'jobs': []})
        if path in ('/', '/healthz'):
            return self.reply(200, 'Geometry Dash web port relay: online\n', 'text/plain; charset=utf-8')
        self.reply(404, {'error': 'Not found'})

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        origin = self.headers.get('Origin')
        if origin and not self.origin_allowed(origin):
            return self.reply(403, {'error': 'This page is not allowed to use this relay'})
        try:
            size = int(self.headers.get('Content-Length', '-1'))
        except ValueError:
            size = -1
        if path == '/mods/install':
            self.close_connection = True
            return self.reply(501, {'error': 'This relay does not prepare new mods for the browser'})
        if path != '/vnet':
            self.close_connection = True
            return self.reply(404, {'error': 'Not found'})
        if size < 0 or size > MAX_MESSAGE:
            self.close_connection = True
            return self.reply(413, b'Invalid relay message size', 'application/octet-stream')
        self.connection.settimeout(15)
        data = self.rfile.read(size)
        try:
            if len(data) != size:
                raise RelayError(400, 'Incomplete relay message')
            result = self.server.relay.exchange(self.headers.get('X-Vnet-Host', ''), int(self.headers.get('X-Vnet-Port', '0')), data)
            status = 200
        except RelayError as error:
            result, status = str(error).encode(), error.status
        except (ValueError, OSError):
            result, status = b'Invalid relay request', 400
        self.reply(status, result, 'application/octet-stream')


def main():
    global MAX_STREAMS, MAX_SESSIONS
    parser = argparse.ArgumentParser(description='Online play relay for the Geometry Dash web port. Pages list it in GD_SERVER.')
    parser.add_argument('--host', default=os.environ.get('HOST', '127.0.0.1'), help='address to listen on (0.0.0.0 on a hosting service)')
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '8120')))
    parser.add_argument('--allow-origin', action='append', default=[], metavar='ORIGIN', help='page address allowed to use the relay, repeatable (default: any page)')
    parser.add_argument('--any-host', action='store_true', help='reach any public HTTPS host, not only Geometry Dash, Newgrounds, Geode and Globed')
    parser.add_argument('--players', type=int, default=int(os.environ.get('GD_RELAY_PLAYERS', '4')), help='players expected at once (sets the connection limits)')
    parser.add_argument('--verbose', action='store_true', help='log every request')
    args = parser.parse_args()
    if not args.any_host:
        os.environ['GD_RELAY_ALLOWLIST_ONLY'] = '1'
    MAX_STREAMS = 16 * max(1, args.players)
    MAX_SESSIONS = 64 * max(1, args.players)
    origins = {origin.rstrip('/') for origin in args.allow_origin} or {'*'}
    origins |= {origin.strip().rstrip('/') for origin in os.environ.get('GD_ALLOWED_ORIGINS', '').split(',') if origin.strip()}
    server = ThreadingHTTPServer((args.host, args.port), RelayHandler)
    server.daemon_threads = True
    server.relay = ModNetworkRelay()
    server.origins = origins
    server.verbose = args.verbose
    shown = 'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host
    print(f'Geometry Dash relay on http://{shown}:{server.server_port}/ (pages: {", ".join(sorted(origins))}; hosts: {"any public" if args.any_host else "Geometry Dash, Newgrounds, Geode, Globed"})', flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.relay.close()
        server.server_close()


if __name__ == '__main__':
    main()
