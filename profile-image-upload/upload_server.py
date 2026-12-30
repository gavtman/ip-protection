"""
Profile Image Upload Server
============================
Zero-dependency Python 3 HTTP server that accepts profile image uploads.

Endpoints
---------
GET  /            Serves index.html
GET  /uploads/<filename>  Serves a previously uploaded file
POST /upload      Accepts multipart/form-data with field "image"

Validation
----------
- Allowed MIME types / magic bytes: JPEG, PNG, GIF, WEBP
- Maximum file size: 5 MB

Usage
-----
    python3 upload_server.py            # listens on 127.0.0.1:8080
    python3 upload_server.py 9000       # custom port (localhost only)
"""

from __future__ import annotations

import email
import email.policy
import io
import json
import mimetypes
import os
import re
import sys
import tempfile
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
# Reject oversized request bodies before reading them into memory. The extra
# allowance covers multipart boundaries and part headers around a 5 MB file.
MAX_BODY_SIZE = MAX_FILE_SIZE + 64 * 1024
UPLOAD_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.(?:jpg|png|gif|webp)$")

# (magic-bytes prefix, canonical extension)
ALLOWED_SIGNATURES: list[tuple[bytes, str]] = [
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"RIFF", ".webp"),   # full check includes bytes[8:12] == b"WEBP"
]

SCRIPT_DIR = Path(__file__).resolve().parent
UPLOADS_DIR = SCRIPT_DIR / "uploads"
INDEX_HTML = SCRIPT_DIR / "index.html"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _detect_image_ext(data: bytes) -> str | None:
    """Return the canonical file extension if *data* starts with a known
    image magic-byte sequence, otherwise return *None*.

    For WEBP files, the RIFF header alone is not sufficient — bytes 8–11
    must also equal ``WEBP`` (the FourCC that distinguishes RIFF/WEBP from
    other RIFF containers such as WAV or AVI)."""
    for sig, ext in ALLOWED_SIGNATURES:
        if data[:len(sig)] == sig:
            if ext == ".webp":
                # RIFF....WEBP — bytes 8-12 must be "WEBP"
                if len(data) >= 12 and data[8:12] == b"WEBP":
                    return ext
                continue
            return ext
    return None


def _json_response(handler: BaseHTTPRequestHandler,
                   status: int,
                   payload: dict) -> None:
    body = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.end_headers()
    handler.wfile.write(body)


# ---------------------------------------------------------------------------
# Request handler
# ---------------------------------------------------------------------------

class ProfileUploadHandler(BaseHTTPRequestHandler):
    # Drop slow/stalled clients instead of tying up a thread forever.
    timeout = 10

    def log_message(self, fmt: str, *args) -> None:  # pragma: no cover
        pass  # silence default access log; tests capture output separately

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------

    def do_GET(self) -> None:
        path = self.path.split("?")[0]

        if path in ("/", "/index.html"):
            self._serve_file(INDEX_HTML, "text/html; charset=utf-8")
            return

        if path.startswith("/uploads/"):
            filename = path[len("/uploads/"):]
            # Only server-generated names are servable. This blocks path
            # traversal (including encoded variants) and directory access.
            if not UPLOAD_FILENAME_RE.fullmatch(filename):
                self.send_error(404, "Not found")
                return
            file_path = UPLOADS_DIR / filename
            # Refuse symlinks escaping the uploads directory.
            try:
                resolved = file_path.resolve(strict=True)
                resolved.relative_to(UPLOADS_DIR.resolve())
            except (OSError, ValueError):
                self.send_error(404, "Not found")
                return
            self._serve_file(resolved)
            return

        self.send_error(404, "Not found")

    def _serve_file(self, file_path: Path,
                    content_type: str | None = None) -> None:
        try:
            if not file_path.is_file():
                self.send_error(404, "Not found")
                return
            data = file_path.read_bytes()
        except OSError:
            self.send_error(404, "Not found")
            return
        if content_type is None:
            content_type, _ = mimetypes.guess_type(str(file_path))
            content_type = content_type or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        # Uploaded bytes are attacker-controlled: never let a browser sniff
        # them into HTML/script, and sandbox direct navigation to the file.
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
        self.end_headers()
        self.wfile.write(data)

    # ------------------------------------------------------------------
    # POST /upload
    # ------------------------------------------------------------------

    def do_POST(self) -> None:
        if self.path.split("?")[0] != "/upload":
            self.send_error(404, "Not found")
            return

        content_type_header = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type_header:
            _json_response(self, 400,
                           {"error": "Content-Type must be multipart/form-data"})
            return

        # Validate Content-Length before reading: a missing/invalid/huge
        # value must not crash the handler or exhaust memory (the old code
        # read the whole declared body, however large, then checked size).
        raw_length = self.headers.get("Content-Length")
        try:
            content_length = int(raw_length) if raw_length is not None else -1
        except ValueError:
            content_length = -1
        if content_length < 0:
            _json_response(self, 400, {"error": "Invalid Content-Length"})
            return
        if content_length > MAX_BODY_SIZE:
            _json_response(
                self, 413,
                {"error": f"File too large. Maximum size is "
                           f"{MAX_FILE_SIZE // (1024 * 1024)} MB"})
            return
        body_bytes = self.rfile.read(content_length)
        if len(body_bytes) != content_length:
            _json_response(self, 400, {"error": "Incomplete request body"})
            return

        # Parse multipart body using the email package (zero external deps,
        # avoids the deprecated cgi.FieldStorage which is removed in Python 3.13)
        mime_msg = email.message_from_bytes(
            b"Content-Type: " + content_type_header.encode("ascii", "ignore")
            + b"\r\n\r\n" + body_bytes,
            policy=email.policy.compat32,
        )

        image_data: bytes | None = None
        found_filename: str | None = None
        payload = mime_msg.get_payload()
        if isinstance(payload, list):
            for part in payload:
                if part.get_param("name", header="Content-Disposition") == "image":
                    found_filename = part.get_filename()
                    image_data = part.get_payload(decode=True)
                    break

        if image_data is None:
            _json_response(self, 400, {"error": "No 'image' field in request"})
            return

        if not found_filename:
            _json_response(self, 400, {"error": "No file selected"})
            return

        # Size check
        if len(image_data) > MAX_FILE_SIZE:
            _json_response(
                self, 413,
                {"error": f"File too large. Maximum size is "
                           f"{MAX_FILE_SIZE // (1024 * 1024)} MB"}
            )
            return

        # Type check via magic bytes
        ext = _detect_image_ext(image_data)
        if ext is None:
            _json_response(
                self, 415,
                {"error": "Unsupported file type. "
                           "Allowed types: JPEG, PNG, GIF, WEBP"}
            )
            return

        # Save atomically with private permissions.
        UPLOADS_DIR.mkdir(mode=0o700, exist_ok=True)
        filename = f"{uuid.uuid4().hex}{ext}"
        dest = UPLOADS_DIR / filename
        fd, tmp_name = tempfile.mkstemp(dir=UPLOADS_DIR, prefix=".upload-")
        try:
            with os.fdopen(fd, "wb") as tmp:
                tmp.write(image_data)
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, dest)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        _json_response(self, 200, {
            "message": "Profile image uploaded successfully",
            "filename": filename,
            "url": f"/uploads/{filename}",
            "size": len(image_data),
        })


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def run(port: int = 8080, *, bind: str = "127.0.0.1") -> None:  # pragma: no cover
    # Localhost by default: this demo has no authentication, so it must not
    # expose an open upload endpoint to the LAN/internet unless the operator
    # explicitly passes bind="0.0.0.0" behind their own access controls.
    # Threading + handler timeout keep one slow client from blocking others.
    server = ThreadingHTTPServer((bind, port), ProfileUploadHandler)
    print(f"Profile Image Upload Server running on http://{bind}:{port}")
    print(f"Uploads directory: {UPLOADS_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")


if __name__ == "__main__":  # pragma: no cover
    try:
        port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        sys.exit("Usage: python3 upload_server.py [port 1-65535]")
    run(port)
