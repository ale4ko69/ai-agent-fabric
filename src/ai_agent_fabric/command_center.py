"""One-project, read-only loopback presentation of the project-data contract."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import secrets
import webbrowser

from .distribution import require_bound_project
from .project_data import project_data
from .project_install import checked_directory


def serve(target: Path, home: Path | None = None) -> None:
    root = checked_directory(target)
    require_bound_project(root, home)
    assets = Path(__file__).resolve().parents[2] / "command-center" / "dist"
    if not (assets / "index.html").is_file():
        raise ValueError("Command Center assets are missing; install a release containing its production build")
    token = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def headers_for(self, status: int, content_type: str, length: int) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()

        def do_GET(self) -> None:
            origin = f"http://127.0.0.1:{self.server.server_port}"
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}" or self.headers.get("Origin") not in (None, origin):
                self.headers_for(403, "text/plain", 0)
                return
            if self.path == "/api/snapshot":
                supplied = self.headers.get("X-Fabric-Session", "")
                if not supplied.isascii() or not hmac.compare_digest(supplied, token):
                    self.headers_for(403, "text/plain", 0)
                    return
                body = json.dumps(project_data(root, home), ensure_ascii=False).encode("utf-8")
                self.headers_for(200, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            # Static names are taken only from the build directory, never from project data.
            relative = "index.html" if self.path == "/" else self.path.removeprefix("/")
            path = assets / relative
            if (not self.path.startswith("/") or "?" in self.path or "#" in self.path
                    or "\\" in relative or any(part in (".", "..") for part in relative.split("/"))
                    or not path.is_file() or not path.resolve().is_relative_to(assets.resolve())):
                self.headers_for(404, "text/plain", 0)
                return
            body = path.read_bytes()
            self.headers_for(200, mimetypes.guess_type(path.name)[0] or "application/octet-stream", len(body))
            self.wfile.write(body)

        def unsupported(self) -> None:
            self.headers_for(405, "text/plain", 0)

        do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_HEAD = unsupported

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    try:
        if not webbrowser.open(f"http://127.0.0.1:{server.server_port}/#{token}"):
            raise OSError("Could not open the local browser")
        print("Command Center is running locally. Press Ctrl+C to stop.", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
