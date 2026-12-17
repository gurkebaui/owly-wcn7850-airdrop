#!/usr/bin/env python3
"""High-speed bidirectional file and folder streaming engine for DirectDrop."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import queue
import re
import shutil
import socket
import socketserver
import tarfile
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Callable

DEFAULT_PORT = 9470
DISCOVERY_PORT = 9471
CHUNK_SIZE = 1024 * 1024  # 1 MiB
SOCKET_BUF_SIZE = 4 * 1024 * 1024  # 4 MiB


def derive_token(ssid: str, psk: str) -> str:
    """Derive shared authentication token from pairing SSID and PSK."""
    payload = f"directdrop:{ssid.strip()}:{psk.strip()}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def safe_name(name: str, fallback: str = "DirectDrop_Item") -> str:
    """Sanitize a filename or directory name to a single safe path component."""
    base = Path(name.replace("\\", "/")).name.strip()
    base = re.sub(r"[\x00-\x1f/]+", "_", base)
    if base in ("", ".", ".."):
        return fallback
    return base


def unique_dest(directory: Path, name: str) -> Path:
    """Return a non-colliding path in directory."""
    clean = safe_name(name)
    candidate = directory / clean
    if not candidate.exists():
        return candidate
    stem = Path(clean).stem if "." in clean and not clean.startswith(".") else clean
    suffix = Path(clean).suffix if "." in clean and not clean.startswith(".") else ""
    idx = 1
    while True:
        alt = directory / f"{stem} ({idx}){suffix}"
        if not alt.exists():
            return alt
        idx += 1


def tune_socket(sock: socket.socket) -> None:
    """Configure TCP_NODELAY and large socket buffers for high throughput."""
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, SOCKET_BUF_SIZE)
        except OSError:
            pass


def _is_safe_tar_member(member: tarfile.TarInfo) -> tuple[bool, Path]:
    """Check that a tar member is a regular file or dir with no path traversal."""
    if not (member.isfile() or member.isdir()):
        return False, Path()
    raw = member.name.replace("\\", "/").lstrip("/")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return False, Path()
    return True, Path(*parts)


class _StreamReader(io.RawIOBase):
    """Readable file-like bridge fed by chunks from a queue."""

    def __init__(self) -> None:
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=16)
        self._buf = bytearray()
        self._eof = False

    def feed(self, data: bytes) -> None:
        if data:
            self._q.put(data)

    def close_feed(self) -> None:
        self._q.put(None)

    def readable(self) -> bool:
        return True

    def readinto(self, b: bytearray | memoryview) -> int:
        if self._eof:
            return 0
        while not self._buf:
            item = self._q.get()
            if item is None:
                self._eof = True
                return 0
            self._buf.extend(item)
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        del self._buf[:n]
        return n


class _StagingEntry:
    """Pending uploaded file or directory awaiting SHA-256 verification commit."""

    def __init__(self, kind: str, tmp_path: Path, final_name: str, total_bytes: int, sha256: str) -> None:
        self.kind = kind
        self.tmp_path = tmp_path
        self.final_name = final_name
        self.total_bytes = total_bytes
        self.sha256 = sha256
        self.created_at = time.monotonic()


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], handler_cls, engine: DirectDropServer) -> None:
        self.engine = engine
        super().__init__(server_address, handler_cls)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        conn, addr = super().get_request()
        tune_socket(conn)
        return conn, addr


class _RequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _check_auth(self) -> bool:
        expected = self.server.engine.token
        got = self.headers.get("X-DirectDrop-Token", "")
        return bool(expected) and got == expected

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _iter_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            while True:
                line = self.rfile.readline()
                if not line:
                    raise EOFError("Unexpected EOF reading chunk header")
                size_hex = line.split(b";", 1)[0].strip()
                size = int(size_hex, 16)
                if size == 0:
                    while True:
                        trailer = self.rfile.readline()
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                remaining = size
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, CHUNK_SIZE))
                    if not chunk:
                        raise EOFError("Unexpected EOF inside chunk")
                    remaining -= len(chunk)
                    yield chunk
                crlf = self.rfile.read(2)
                if crlf != b"\r\n":
                    raise ValueError("Invalid chunk terminator")
        else:
            remaining = int(self.headers.get("Content-Length", "0") or "0")
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, CHUNK_SIZE))
                if not chunk:
                    raise EOFError("Unexpected EOF reading body")
                remaining -= len(chunk)
                yield chunk

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/info":
            auth_ok = self._check_auth()
            self._send_json(
                200,
                {
                    "app": "directdrop",
                    "version": "1.0",
                    "hostname": socket.gethostname(),
                    "auth_ok": auth_ok,
                    "auto_accept": self.server.engine.auto_accept if auth_ok else None,
                },
            )
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        engine: DirectDropServer = self.server.engine
        if not self._check_auth():
            self._send_json(401, {"error": "invalid pairing token"})
            return

        if self.path == "/api/offer":
            try:
                data = self._read_json_body()
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
                return
            sender = str(data.get("sender") or self.client_address[0])
            items = list(data.get("items") or [])
            accepted = engine.evaluate_offer(sender, items, self.client_address[0])
            if accepted:
                self._send_json(200, {"accepted": True})
            else:
                self._send_json(403, {"accepted": False, "error": "declined"})
            return

        if self.path == "/api/upload":
            self._handle_upload(engine)
            return

        if self.path == "/api/commit":
            try:
                data = self._read_json_body()
                staging_id = str(data["staging_id"])
                final_path, total_bytes, kind = engine.commit_staging(staging_id)
                self._send_json(
                    200,
                    {"ok": True, "path": str(final_path), "bytes": total_bytes, "type": kind},
                )
            except KeyError:
                self._send_json(404, {"error": "unknown staging_id"})
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return

        if self.path == "/api/abort":
            try:
                data = self._read_json_body()
                staging_id = str(data.get("staging_id", ""))
                engine.discard_staging(staging_id)
                self._send_json(200, {"ok": True})
            except Exception as exc:
                self._send_json(400, {"error": str(exc)})
            return

        self._send_json(404, {"error": "not found"})

    def _handle_upload(self, engine: DirectDropServer) -> None:
        kind = self.headers.get("X-DirectDrop-Type", "file")
        raw_name = urllib.parse.unquote(self.headers.get("X-DirectDrop-Name", "file"))
        name = safe_name(raw_name)
        declared_size = int(self.headers.get("X-DirectDrop-Size", "0") or "0")
        sender = urllib.parse.unquote(self.headers.get("X-DirectDrop-Sender", self.client_address[0]))

        dl_dir = engine.download_dir
        dl_dir.mkdir(parents=True, exist_ok=True)
        staging_id = uuid.uuid4().hex
        hasher = hashlib.sha256()
        total_bytes = 0
        t0 = time.monotonic()

        if kind == "file":
            tmp_path = dl_dir / f".directdrop_{staging_id}.part"
            try:
                with tmp_path.open("wb") as fh:
                    for chunk in self._iter_body():
                        fh.write(chunk)
                        hasher.update(chunk)
                        total_bytes += len(chunk)
                        engine.report_recv_progress(sender, name, total_bytes, declared_size, t0)
            except Exception as exc:
                tmp_path.unlink(missing_ok=True)
                engine.report_recv_progress(sender, name, 0, 0, t0, done=True, error=str(exc))
                self._send_json(400, {"error": str(exc)})
                return
        elif kind == "tar":
            tmp_path = dl_dir / f".directdrop_{staging_id}_dir"
            tmp_path.mkdir(parents=True, exist_ok=True)
            stream = _StreamReader()
            extract_err: list[Exception] = []

            def extract_worker() -> None:
                try:
                    with tarfile.open(fileobj=stream, mode="r|") as tf:
                        for member in tf:
                            ok, rel = _is_safe_tar_member(member)
                            if not ok:
                                continue
                            target = tmp_path / rel
                            if member.isdir():
                                target.mkdir(parents=True, exist_ok=True)
                            elif member.isfile():
                                target.parent.mkdir(parents=True, exist_ok=True)
                                src_f = tf.extractfile(member)
                                if src_f is None:
                                    continue
                                with src_f, target.open("wb") as out_f:
                                    shutil.copyfileobj(src_f, out_f, length=CHUNK_SIZE)
                except Exception as exc:
                    extract_err.append(exc)

            worker = threading.Thread(target=extract_worker, daemon=True)
            worker.start()
            try:
                for chunk in self._iter_body():
                    hasher.update(chunk)
                    total_bytes += len(chunk)
                    stream.feed(chunk)
                    engine.report_recv_progress(sender, name, total_bytes, declared_size, t0)
            except Exception as exc:
                stream.close_feed()
                worker.join(timeout=5)
                shutil.rmtree(tmp_path, ignore_errors=True)
                engine.report_recv_progress(sender, name, 0, 0, t0, done=True, error=str(exc))
                self._send_json(400, {"error": str(exc)})
                return

            stream.close_feed()
            worker.join()
            if extract_err:
                shutil.rmtree(tmp_path, ignore_errors=True)
                err_msg = str(extract_err[0])
                engine.report_recv_progress(sender, name, 0, 0, t0, done=True, error=err_msg)
                self._send_json(400, {"error": err_msg})
                return
        else:
            self._send_json(400, {"error": f"unsupported type: {kind}"})
            return

        digest = hasher.hexdigest()
        engine.add_staging(staging_id, _StagingEntry(kind, tmp_path, name, total_bytes, digest))
        self._send_json(
            200,
            {"ok": True, "staging_id": staging_id, "bytes": total_bytes, "sha256": digest},
        )


class DirectDropServer:
    """Threaded HTTP file/folder receiver for DirectDrop."""

    def __init__(
        self,
        download_dir: Path,
        token: str,
        port: int = DEFAULT_PORT,
        auto_accept: bool = True,
        on_offer: Callable[[str, list[dict]], bool] | None = None,
        on_progress: Callable[[str, str, int, int, float, bool, str], None] | None = None,
        on_received: Callable[[Path, str, int, float], None] | None = None,
    ) -> None:
        self.download_dir = Path(download_dir)
        self.token = token
        self.port = port
        self.auto_accept = auto_accept
        self.on_offer = on_offer
        self.on_progress = on_progress
        self.on_received = on_received

        self._lock = threading.Lock()
        self._staging: dict[str, _StagingEntry] = {}
        self._httpd: _ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._last_progress_ts = 0.0

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        self._httpd = _ThreadingHTTPServer(("0.0.0.0", self.port), _RequestHandler, self)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
        with self._lock:
            for entry in self._staging.values():
                if entry.tmp_path.is_dir():
                    shutil.rmtree(entry.tmp_path, ignore_errors=True)
                else:
                    entry.tmp_path.unlink(missing_ok=True)
            self._staging.clear()

    def evaluate_offer(self, sender: str, items: list[dict], remote_ip: str) -> bool:
        if self.auto_accept or self.on_offer is None:
            return True
        try:
            return bool(self.on_offer(f"{sender} ({remote_ip})", items))
        except Exception:
            return False

    def report_recv_progress(
        self,
        sender: str,
        name: str,
        done_bytes: int,
        total_bytes: int,
        t0: float,
        done: bool = False,
        error: str = "",
    ) -> None:
        if self.on_progress is None:
            return
        now = time.monotonic()
        if not done and now - self._last_progress_ts < 0.08:
            return
        self._last_progress_ts = now
        elapsed = max(now - t0, 1e-6)
        mbps = (done_bytes / (1024 * 1024)) / elapsed
        self.on_progress(sender, name, done_bytes, total_bytes, mbps, done, error)

    def add_staging(self, staging_id: str, entry: _StagingEntry) -> None:
        with self._lock:
            # Sweep abandoned staging entries older than 10 minutes
            now = time.monotonic()
            stale = [k for k, v in self._staging.items() if now - v.created_at > 600]
            for k in stale:
                old = self._staging.pop(k)
                if old.tmp_path.is_dir():
                    shutil.rmtree(old.tmp_path, ignore_errors=True)
                else:
                    old.tmp_path.unlink(missing_ok=True)
            self._staging[staging_id] = entry

    def commit_staging(self, staging_id: str) -> tuple[Path, int, str]:
        with self._lock:
            entry = self._staging.pop(staging_id)
        final_path = unique_dest(self.download_dir, entry.final_name)
        if entry.kind == "tar":
            # If the tar archive has a single top-level dir matching final_name, unwrap it cleanly
            children = list(entry.tmp_path.iterdir())
            if len(children) == 1 and children[0].is_dir() and children[0].name == entry.final_name:
                children[0].rename(final_path)
                shutil.rmtree(entry.tmp_path, ignore_errors=True)
            else:
                entry.tmp_path.rename(final_path)
        else:
            entry.tmp_path.rename(final_path)
        elapsed = max(time.monotonic() - entry.created_at, 1e-3)
        mbps = (entry.total_bytes / (1024 * 1024)) / elapsed
        if self.on_progress is not None:
            self.on_progress("", entry.final_name, entry.total_bytes, entry.total_bytes, mbps, True, "")
        if self.on_received is not None:
            self.on_received(final_path, entry.kind, entry.total_bytes, mbps)
        return final_path, entry.total_bytes, entry.kind

    def discard_staging(self, staging_id: str) -> None:
        with self._lock:
            entry = self._staging.pop(staging_id, None)
        if entry is not None:
            if entry.tmp_path.is_dir():
                shutil.rmtree(entry.tmp_path, ignore_errors=True)
            else:
                entry.tmp_path.unlink(missing_ok=True)


@dataclass
class DiscoveredPeer:
    ip: str
    hostname: str
    port: int
    auth_ok: bool
    via: str
    last_seen: float


def probe_peer(ip: str, token: str, port: int = DEFAULT_PORT, timeout: float = 0.7) -> DiscoveredPeer | None:
    """Query a DirectDrop peer's /api/info endpoint directly."""
    conn = http.client.HTTPConnection(ip, port, timeout=timeout)
    try:
        conn.request("GET", "/api/info", headers={"X-DirectDrop-Token": token})
        resp = conn.getresponse()
        if resp.status != 200:
            return None
        data = json.loads(resp.read().decode("utf-8"))
        if data.get("app") != "directdrop":
            return None
        return DiscoveredPeer(
            ip=ip,
            hostname=str(data.get("hostname") or ip),
            port=port,
            auth_ok=bool(data.get("auth_ok", False)),
            via="Direct" if ip.startswith("10.213.42.") else "LAN",
            last_seen=time.monotonic(),
        )
    except Exception:
        return None
    finally:
        conn.close()


class DiscoveryService:
    """Broadcasts UDP beacons and discovers DirectDrop peers on ddrop0 and LAN."""

    def __init__(self, get_token: Callable[[], str], http_port: int = DEFAULT_PORT) -> None:
        self._get_token = get_token
        self._http_port = http_port
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._peers: dict[str, DiscoveredPeer] = {}
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if self._threads:
            return
        self._stop.clear()
        for fn in (self._listen_loop, self._beacon_loop):
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=1.5)
        self._threads.clear()

    def get_peers(self) -> list[DiscoveredPeer]:
        now = time.monotonic()
        with self._lock:
            stale = [ip for ip, p in self._peers.items() if now - p.last_seen > 12.0]
            for ip in stale:
                self._peers.pop(ip, None)
            return sorted(self._peers.values(), key=lambda p: (0 if p.via == "Direct" else 1, p.hostname))

    def _listen_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", DISCOVERY_PORT))
            sock.settimeout(1.0)
        except OSError:
            sock.close()
            return

        local_ips = _get_local_ipv4s()
        while not self._stop.is_set():
            try:
                raw, (src_ip, _) = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            if src_ip in local_ips and not src_ip.startswith("127."):
                continue
            try:
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("app") != "directdrop":
                    continue
                port = int(msg.get("port") or DEFAULT_PORT)
                token = self._get_token()
                peer = probe_peer(src_ip, token, port=port, timeout=0.6)
                if peer is not None:
                    with self._lock:
                        self._peers[src_ip] = peer
            except Exception:
                continue
        sock.close()

    def _beacon_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            sock.close()
            return

        hostname = socket.gethostname()
        while not self._stop.is_set():
            token = self._get_token()
            payload = json.dumps(
                {
                    "app": "directdrop",
                    "host": hostname,
                    "port": self._http_port,
                    "hint": token[:12],
                }
            ).encode("utf-8")
            targets = ["255.255.255.255", "10.213.42.255", "10.213.42.1", "10.213.42.2"]
            for dst in targets:
                try:
                    sock.sendto(payload, (dst, DISCOVERY_PORT))
                except OSError:
                    pass
            # Also actively probe direct P2P partner IP if ddrop0 is up
            local_ips = _get_local_ipv4s()
            partner_ip = None
            if "10.213.42.1" in local_ips:
                partner_ip = "10.213.42.2"
            elif "10.213.42.2" in local_ips:
                partner_ip = "10.213.42.1"
            if partner_ip:
                peer = probe_peer(partner_ip, token, port=self._http_port, timeout=0.5)
                if peer is not None:
                    with self._lock:
                        self._peers[partner_ip] = peer
            self._stop.wait(2.0)
        sock.close()


def _get_local_ipv4s() -> set[str]:
    ips: set[str] = {"127.0.0.1"}
    try:
        out = os.popen("ip -4 -o addr show").read()
        for m in re.finditer(r"inet\s+([0-9.]+)", out):
            ips.add(m.group(1))
    except Exception:
        pass
    return ips


class _ChunkedTarFeed:
    """Streams uncompressed tar archive over HTTP chunked encoding in a single pass."""

    def __init__(
        self,
        conn: http.client.HTTPConnection,
        on_chunk_bytes: Callable[[int], None],
        cancel_event: threading.Event | None,
    ) -> None:
        self.conn = conn
        self.on_chunk_bytes = on_chunk_bytes
        self.cancel_event = cancel_event
        self.hasher = hashlib.sha256()
        self.total_bytes = 0
        self._buf = bytearray()

    def write(self, data: bytes) -> int:
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise InterruptedError("Übertragung abgebrochen")
        self._buf.extend(data)
        while len(self._buf) >= CHUNK_SIZE:
            self._flush_one(bytes(self._buf[:CHUNK_SIZE]))
            del self._buf[:CHUNK_SIZE]
        return len(data)

    def _flush_one(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.hasher.update(chunk)
        self.total_bytes += len(chunk)
        hdr = f"{len(chunk):x}\r\n".encode("ascii")
        self.conn.send(hdr + chunk + b"\r\n")
        self.on_chunk_bytes(self.total_bytes)

    def finish(self) -> None:
        if self._buf:
            self._flush_one(bytes(self._buf))
            self._buf.clear()
        self.conn.send(b"0\r\n\r\n")


def _estimate_dir_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            try:
                total += (Path(dirpath) / fn).stat().st_size
            except OSError:
                pass
    return total


def send_paths(
    peer_ip: str,
    token: str,
    paths: list[Path],
    port: int = DEFAULT_PORT,
    progress_cb: Callable[[int, int, str, int, int, float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> list[dict]:
    """Send a list of files and/or folders to a DirectDrop peer with SHA-256 verification."""
    items_meta = []
    for p in paths:
        if p.is_dir():
            items_meta.append({"name": p.name, "type": "tar", "size": _estimate_dir_bytes(p)})
        else:
            items_meta.append({"name": p.name, "type": "file", "size": p.stat().st_size})

    # 1. Request approval via /api/offer
    offer_conn = http.client.HTTPConnection(peer_ip, port, timeout=35.0)
    try:
        offer_body = json.dumps({"sender": socket.gethostname(), "items": items_meta}).encode("utf-8")
        offer_conn.request(
            "POST",
            "/api/offer",
            body=offer_body,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(offer_body)),
                "X-DirectDrop-Token": token,
            },
        )
        resp = offer_conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        if resp.status == 401:
            raise PermissionError("Authentifizierung fehlgeschlagen (Code/Passwort stimmt nicht überein).")
        if resp.status == 403:
            raise PermissionError("Übertragung vom Empfänger abgelehnt.")
        if resp.status != 200:
            raise RuntimeError(f"Offer fehlgeschlagen (HTTP {resp.status}): {raw}")
    finally:
        offer_conn.close()

    # 2. Stream each file or folder
    results: list[dict] = []
    sender_name = urllib.parse.quote(socket.gethostname())
    total_items = len(paths)
    for idx, p in enumerate(paths, start=1):
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("Übertragung abgebrochen")

        is_dir = p.is_dir()
        est_size = items_meta[idx - 1]["size"]
        t0 = time.monotonic()
        last_ui_ts = 0.0

        def report(done_bytes: int, force: bool = False) -> None:
            nonlocal last_ui_ts
            if progress_cb is None:
                return
            now = time.monotonic()
            if not force and now - last_ui_ts < 0.08:
                return
            last_ui_ts = now
            elapsed = max(now - t0, 1e-6)
            mbps = (done_bytes / (1024 * 1024)) / elapsed
            progress_cb(idx, total_items, p.name, done_bytes, est_size, mbps)

        conn = http.client.HTTPConnection(peer_ip, port, timeout=60.0)
        staging_id = ""
        try:
            conn.connect()
            if conn.sock is not None:
                tune_socket(conn.sock)
            conn.putrequest("POST", "/api/upload")
            conn.putheader("X-DirectDrop-Token", token)
            conn.putheader("X-DirectDrop-Type", "tar" if is_dir else "file")
            conn.putheader("X-DirectDrop-Name", urllib.parse.quote(p.name))
            conn.putheader("X-DirectDrop-Size", str(est_size))
            conn.putheader("X-DirectDrop-Sender", sender_name)

            if is_dir:
                conn.putheader("Transfer-Encoding", "chunked")
                conn.endheaders()
                feeder = _ChunkedTarFeed(conn, lambda n: report(n), cancel_event)
                with tarfile.open(fileobj=feeder, mode="w|", format=tarfile.PAX_FORMAT) as tf:
                    tf.add(p, arcname=p.name, recursive=True)
                feeder.finish()
                client_sha = feeder.hasher.hexdigest()
                sent_bytes = feeder.total_bytes
            else:
                conn.putheader("Content-Length", str(est_size))
                conn.endheaders()
                hasher = hashlib.sha256()
                sent_bytes = 0
                with p.open("rb") as fh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise InterruptedError("Übertragung abgebrochen")
                        chunk = fh.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        conn.send(chunk)
                        hasher.update(chunk)
                        sent_bytes += len(chunk)
                        report(sent_bytes)
                client_sha = hasher.hexdigest()

            resp = conn.getresponse()
            up_data = json.loads(resp.read().decode("utf-8"))
            if resp.status != 200 or not up_data.get("ok"):
                raise RuntimeError(up_data.get("error", f"Upload HTTP {resp.status}"))
            staging_id = str(up_data["staging_id"])
            if up_data.get("sha256") != client_sha:
                raise RuntimeError(
                    f"SHA-256 Prüfsummenfehler bei {p.name} ({client_sha[:10]} != {str(up_data.get('sha256'))[:10]})"
                )
            report(sent_bytes, force=True)
        except Exception:
            if staging_id:
                _send_abort(peer_ip, port, token, staging_id)
            raise
        finally:
            conn.close()

        # 3. Commit verified upload
        c_conn = http.client.HTTPConnection(peer_ip, port, timeout=15.0)
        try:
            body = json.dumps({"staging_id": staging_id}).encode("utf-8")
            c_conn.request(
                "POST",
                "/api/commit",
                body=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Length": str(len(body)),
                    "X-DirectDrop-Token": token,
                },
            )
            c_resp = c_conn.getresponse()
            c_data = json.loads(c_resp.read().decode("utf-8"))
            if c_resp.status != 200 or not c_data.get("ok"):
                raise RuntimeError(c_data.get("error", f"Commit HTTP {c_resp.status}"))
            elapsed = max(time.monotonic() - t0, 1e-6)
            mbps = (sent_bytes / (1024 * 1024)) / elapsed
            results.append(
                {
                    "name": p.name,
                    "bytes": sent_bytes,
                    "mbps": mbps,
                    "sha256": client_sha,
                    "remote_path": c_data.get("path", ""),
                }
            )
        finally:
            c_conn.close()

    return results


def _send_abort(peer_ip: str, port: int, token: str, staging_id: str) -> None:
    conn = http.client.HTTPConnection(peer_ip, port, timeout=5.0)
    try:
        body = json.dumps({"staging_id": staging_id}).encode("utf-8")
        conn.request(
            "POST",
            "/api/abort",
            body=body,
            headers={
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
                "X-DirectDrop-Token": token,
            },
        )
        conn.getresponse().read()
    except Exception:
        pass
    finally:
        conn.close()


def _run_selftest() -> int:
    token = derive_token("DIRECT-DD-TEST", "1234-5678")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        src_dir = root / "src"
        dst_dir = root / "dst"
        src_dir.mkdir()
        dst_dir.mkdir()

        # 1. Create a 16 MiB binary test file
        bin_file = src_dir / "payload.bin"
        raw_data = os.urandom(16 * 1024 * 1024)
        bin_file.write_bytes(raw_data)
        expected_bin_sha = hashlib.sha256(raw_data).hexdigest()

        # 2. Create a nested test folder
        folder = src_dir / "Schule_Ordner"
        (folder / "sub").mkdir(parents=True)
        (folder / "notiz.txt").write_text("Hallo Banknachbar!\n", encoding="utf-8")
        sub_bytes = os.urandom(2 * 1024 * 1024)
        (folder / "sub" / "daten.bin").write_bytes(sub_bytes)

        received_events: list[tuple[Path, str, int]] = []
        srv = DirectDropServer(
            download_dir=dst_dir,
            token=token,
            port=0,
            auto_accept=True,
            on_received=lambda p, k, b, _mbps: received_events.append((p, k, b)),
        )
        port = srv.start()
        try:
            peer = probe_peer("127.0.0.1", token, port=port)
            assert peer is not None and peer.auth_ok, "probe_peer failed"
            results = send_paths("127.0.0.1", token, [bin_file, folder], port=port)
            assert len(results) == 2
            assert len(received_events) == 2

            recv_bin = dst_dir / "payload.bin"
            assert recv_bin.exists()
            assert hashlib.sha256(recv_bin.read_bytes()).hexdigest() == expected_bin_sha

            recv_folder = dst_dir / "Schule_Ordner"
            assert (recv_folder / "notiz.txt").read_text(encoding="utf-8") == "Hallo Banknachbar!\n"
            assert (recv_folder / "sub" / "daten.bin").read_bytes() == sub_bytes

            for r in results:
                print(
                    f"SELFTEST OK: {r['name']} -> {r['bytes']:,} bytes "
                    f"({r['mbps']:.1f} MB/s, sha256={r['sha256'][:12]}...)"
                )
        finally:
            srv.stop()
    return 0


if __name__ == "__main__":
    import sys

    if "--selftest" in sys.argv:
        raise SystemExit(_run_selftest())
