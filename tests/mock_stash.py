#!/usr/bin/env python3
"""Mock Clash/Mihomo/Stash controller for tests. Listens on 127.0.0.1 only (pure stdlib)."""
from __future__ import annotations

import argparse
import json
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote


class StashState:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.lock = threading.Lock()
        self.now = "node-a"
        self.nodes = ["node-a", "node-b", "DIRECT", "套餐到期"]
        self.group = "GitHub"
        self.group_type = "Selector"
        self.hits: list[dict] = []
        self.redirect = False
        self.fail_get = 0
        self.connections: list[dict] = []
        self.node_meta: dict[str, dict] = {}
        self.delays: dict[str, object] = {}
        if path and path.exists():
            self._load()
        elif path:
            self.flush()

    def _load(self) -> None:
        if not self.path:
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for key in (
            "now",
            "nodes",
            "group",
            "group_type",
            "hits",
            "redirect",
            "fail_get",
            "connections",
            "node_meta",
            "delays",
        ):
            if key in data:
                setattr(self, key, data[key])

    def flush(self) -> None:
        if not self.path:
            return
        payload = {
            "now": self.now,
            "nodes": self.nodes,
            "group": self.group,
            "group_type": self.group_type,
            "hits": self.hits,
            "redirect": self.redirect,
            "fail_get": self.fail_get,
            "connections": self.connections,
            "node_meta": self.node_meta,
            "delays": self.delays,
        }
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self.path)


def make_handler(state: StashState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            return

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _send(self, code: int, body: bytes = b"", extra: dict | None = None) -> None:
            data = body
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if data:
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        def _hit(self, method: str, body: bytes = b"") -> None:
            path, _, query = self.path.partition("?")
            with state.lock:
                state.hits.append(
                    {
                        "method": method,
                        "path": path,
                        "query": query,
                        "body": body.decode("utf-8", "replace"),
                        "authorization": self.headers.get("Authorization", ""),
                    }
                )
                state.flush()

        def do_GET(self):  # noqa: N802
            self._hit("GET")
            path = self.path.split("?", 1)[0]
            with state.lock:
                redirect = state.redirect
                fail_get = state.fail_get
                proxies_map = {
                    state.group: {
                        "name": state.group,
                        "type": state.group_type,
                        "now": state.now,
                        "all": list(state.nodes),
                    }
                }
                for node_name, meta in state.node_meta.items():
                    if node_name != state.group:
                        proxies_map[node_name] = dict(meta)
                payload = {"proxies": proxies_map}
                connections = {"connections": list(state.connections)}
                delays = dict(state.delays)
            if path == "/proxies" and redirect:
                self._send(302, b"", {"Location": "/stolen"})
                return
            if path == "/proxies" and fail_get:
                self._send(fail_get, b"{}")
                return
            if path == "/proxies":
                self._send(200, json.dumps(payload).encode())
                return
            if path.startswith("/proxies/") and path.endswith("/delay"):
                raw_name = path[len("/proxies/") : -len("/delay")]
                node_name = unquote(raw_name)
                if node_name not in delays:
                    self._send(404, b"{}")
                    return
                spec = delays[node_name]
                if isinstance(spec, dict):
                    sleep_sec = float(spec.get("sleep") or 0)
                    if sleep_sec > 0:
                        time.sleep(sleep_sec)
                    status = int(spec.get("status", 200))
                    if "body" in spec:
                        body_obj = spec["body"]
                    else:
                        body_obj = {}
                        if "delay" in spec:
                            body_obj["delay"] = spec["delay"]
                        if "alive" in spec:
                            body_obj["alive"] = spec["alive"]
                    self._send(status, json.dumps(body_obj).encode())
                    return
                if isinstance(spec, (int, float)) and not isinstance(spec, bool) and spec > 0:
                    self._send(200, json.dumps({"delay": int(spec)}).encode())
                    return
                self._send(504, json.dumps({"message": "timeout"}).encode())
                return
            if path == "/connections":
                self._send(200, json.dumps(connections).encode())
                return
            self._send(404, b"{}")

        def do_PUT(self):  # noqa: N802
            body = self._body()
            self._hit("PUT", body)
            path = self.path.split("?", 1)[0]
            if path.startswith("/proxies/"):
                try:
                    name = json.loads(body.decode()).get("name")
                except ValueError:
                    self._send(400, b"{}")
                    return
                with state.lock:
                    state.now = name
                    state.flush()
                self._send(204, b"")
                return
            self._send(404, b"{}")

        def do_DELETE(self):  # noqa: N802
            self._hit("DELETE")
            self._send(200, b"{}")

        def do_PATCH(self):  # noqa: N802
            body = self._body()
            self._hit("PATCH", body)
            self._send(200, b"{}")

    return Handler


def wait_for_server(api: str, state: StashState, attempts: int = 50) -> bool:
    """Wait until mock controller accepts HTTP requests using pure stdlib urllib."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    for _ in range(attempts):
        try:
            with opener.open(api + "/health", timeout=0.2) as resp:
                status = resp.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
        except Exception:
            time.sleep(0.02)
            continue
        if status == 404:
            with state.lock:
                state.hits.clear()
            return True
    return False


class _LoopbackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def server_bind(self):
        # Skip HTTPServer's socket.getfqdn("127.0.0.1") reverse DNS lookup,
        # which can stall ~34s on macOS CI runners.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


def serve(state: StashState) -> ThreadingHTTPServer:
    # Bind port 0 so the OS assigns a free loopback port without requiring lsof.
    server = _LoopbackHTTPServer(("127.0.0.1", 0), make_handler(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True)
    parser.add_argument("--port-file", required=True)
    args = parser.parse_args()
    state = StashState(Path(args.state))
    server = serve(state)
    Path(args.port_file).write_text(str(server.server_address[1]), encoding="utf-8")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
