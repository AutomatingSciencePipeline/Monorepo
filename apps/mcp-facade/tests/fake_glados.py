"""A tiny stand-in for the GLADOS /api/cli routes, for local end-to-end tests.

Handlers are written from the contract table in docs/docs/infrastructure/agentic_roadmap.md
(Appendix B), not from the server code. Every request is recorded in `server.requests` so a
test can assert how many calls a tool made (I-1) and what it sent (I-2).
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple

VALID_TOKEN = "fake-valid-token"
KNOWN_EXP_ID = "0123456789abcdef01234567"
# A running experiment the user owns, and a running one that is only shared with the user
RUNNING_EXP_ID = "aaaaaaaaaaaaaaaaaaaaaaaa"
SHARED_EXP_ID = "bbbbbbbbbbbbbbbbbbbbbbbb"
UPLOAD_ROUTE = "/api/cli/uploadFile"
UPLOADED_FILE_ID = "fedcba9876543210fedcba98"
# These routes read a JSON body, so the real server cannot serve them a multipart form
_JSON_ROUTES = frozenset({"/api/cli/status", "/api/cli/queryExp", "/api/cli/cancelExp"})

EXPERIMENT = {
    "id": KNOWN_EXP_ID,
    "name": "addNums sweep",
    "tags": ["private-tag"],
    "status": "COMPLETED",
    "started_on": 1760000000000,
    "current_permutation": 100,
    "total_permutations": 100,
    "secret_field": "should never reach the agent",
}

_OBJECT_ID = re.compile(r"[0-9a-f]{24}")
_BOUNDARY = re.compile(r'boundary="?([^";]+)"?')
_PART_NAME = re.compile(rb'[; ]name="([^"]*)"')
_PART_FILENAME = re.compile(rb'filename="([^"]*)"')


class RecordedRequest(NamedTuple):
    path: str
    fields: dict
    # Multipart file parts: name -> (filename, content bytes). Empty for a JSON request.
    files: dict


def parse_multipart(content_type: str, raw: bytes):
    """Split a multipart/form-data body into (text fields, file parts) without changing any byte."""
    boundary = _BOUNDARY.search(content_type).group(1).encode("ascii")
    fields, files = {}, {}
    # The first piece is the empty preamble and the last is the closing "--"
    for part in raw.split(b"--" + boundary)[1:-1]:
        headers, _, content = part.removeprefix(b"\r\n").removesuffix(b"\r\n").partition(b"\r\n\r\n")
        name = _PART_NAME.search(headers).group(1).decode("utf-8")
        filename = _PART_FILENAME.search(headers)
        if filename:
            files[name] = (filename.group(1).decode("utf-8"), content)
        else:
            fields[name] = content.decode("utf-8")
    return fields, files


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # pylint: disable=invalid-name
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        content_type = self.headers.get("Content-Type", "")
        is_multipart = content_type.startswith("multipart/form-data")
        if is_multipart:
            fields, files = parse_multipart(content_type, raw)
            token = fields.get("userToken")
        else:
            fields, files = json.loads(raw or b"{}"), {}
            token = fields.get("token")
        self.server.requests.append(RecordedRequest(self.path, fields, files))

        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "https://example.com/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif is_multipart and self.path in _JSON_ROUTES:
            self._send(400, {"error": "Other"})
        elif token != VALID_TOKEN:
            self._send(401, {"error": "unauthorized"})
        elif self.path == UPLOAD_ROUTE:
            if "file" in files:
                self._send(200, {"message": "Upload successful", "fileId": UPLOADED_FILE_ID,
                                 "fileName": files["file"][0], "reuse": False})
            else:
                self._send(400, {"message": "File or userToken missing"})
        elif self.path == "/api/cli/status":
            if fields.get("eid") == KNOWN_EXP_ID:
                self._send(200, {"success": True, "status": "COMPLETED", "current_permutation": 100,
                                 "total_permutations": 100, "secret_field": "leak"})
            elif fields.get("eid") == RUNNING_EXP_ID:
                status = "CANCELLED" if RUNNING_EXP_ID in self.server.cancelled else "RUNNING"
                self._send(200, {"success": True, "status": status, "current_permutation": 3,
                                 "total_permutations": 100})
            else:
                self._send(200, {"success": False, "error": "not_found"})
        elif self.path == "/api/cli/queryExp":
            matches = [EXPERIMENT] if fields.get("exp_title") in ("*", EXPERIMENT["name"]) else []
            self._send(200, {"success": True, "matches": matches})
        elif self.path == "/api/cli/cancelExp":
            self._cancel(fields.get("eid"))
        else:
            self._send(404, {"error": "no route"})

    def _cancel(self, eid):
        if not isinstance(eid, str) or not _OBJECT_ID.fullmatch(eid):
            self._send(400, {"error": "Other"})
        elif not self.server.audit_healthy:
            # Fail closed: without an audit record nothing is cancelled
            self._send(503, {"success": False, "error": "degraded"})
        elif eid == SHARED_EXP_ID:
            self._send(403, {"success": False, "error": "forbidden"})
        elif eid == KNOWN_EXP_ID:
            self._send(409, {"success": False, "error": "not_cancellable", "status": "COMPLETED"})
        elif eid != RUNNING_EXP_ID:
            # Also the answer for an experiment that belongs to someone else
            self._send(404, {"success": False, "error": "not_found"})
        elif eid in self.server.cancelled:
            self._send(200, {"success": True, "eid": eid, "outcome": "already_cancelled", "status": "CANCELLED",
                             "job_termination_confirmed": False})
        else:
            self.server.cancelled.add(eid)
            self._send(202, {"success": True, "eid": eid, "outcome": "cancel_requested", "status": "CANCELLED",
                             "job_termination_confirmed": False})

    def _send(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        pass


def start():
    """Start the server on a free localhost port. Returns (server, base_url)."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.requests = []
    server.cancelled = set()
    # Set to False to make state-changing routes answer 503 "degraded"
    server.audit_healthy = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"
