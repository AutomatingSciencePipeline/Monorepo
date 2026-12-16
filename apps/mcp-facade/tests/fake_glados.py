"""A tiny stand-in for the GLADOS routes the facade calls, for local end-to-end tests.

Handlers are written from the contract table in docs/docs/infrastructure/agentic_roadmap.md
(Appendix B), not from the server code. Every request is recorded in `server.requests` so a
test can assert how many calls a tool made (I-1) and what it sent (I-2).
"""
import hashlib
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
AUDIT_HEALTH_ROUTE = "/api/cli/auditHealth"
# These routes read a JSON body, so the real server cannot serve them a multipart form
_JSON_ROUTES = frozenset({"/api/cli/status", "/api/cli/queryExp", "/api/cli/cancelExp", AUDIT_HEALTH_ROUTE})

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

START_ROUTE_PREFIX = "/api/experiments/start/"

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


def _looks_like_yaml_mapping(content: bytes) -> bool:
    # The real server parses the YAML; this is only enough to tell a mapping from junk
    try:
        return ":" in content.decode("utf-8")
    except UnicodeDecodeError:
        return False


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

        routes = {
            "/api/cli/status": self._status,
            "/api/cli/queryExp": self._query,
            "/api/cli/cancelExp": self._cancel,
            "/api/cli/uploadFile": self._upload,
            "/api/cli/submitExp": self._submit,
        }
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "https://example.com/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif is_multipart and self.path in _JSON_ROUTES:
            self._send(400, {"error": "Other"})
        elif self.path == AUDIT_HEALTH_ROUTE:
            # Answered before the token check, like the real route: in an outage the token lookup fails too
            self._audit_health(token)
        elif token != VALID_TOKEN:
            self._send(401, {"error": "unauthorized"})
        elif self.path.startswith(START_ROUTE_PREFIX):
            self._start(self.path.removeprefix(START_ROUTE_PREFIX))
        elif self.path in routes:
            routes[self.path](fields, files)
        else:
            self._send(404, {"error": "no route"})

    def _status(self, fields, _files):
        eid = fields.get("eid")
        if eid == KNOWN_EXP_ID:
            self._send(200, {"success": True, "status": "COMPLETED", "current_permutation": 100,
                             "total_permutations": 100, "secret_field": "leak"})
        elif eid in self.server.experiments:
            self._send(200, {"success": True, "status": self.server.experiments[eid],
                             "current_permutation": 3, "total_permutations": 100})
        else:
            self._send(200, {"success": False, "error": "not_found"})

    def _query(self, fields, _files):
        matches = [EXPERIMENT] if fields.get("exp_title") in ("*", EXPERIMENT["name"]) else []
        self._send(200, {"success": True, "matches": matches})

    def _cancel(self, fields, _files):
        eid = fields.get("eid")
        experiments = self.server.experiments
        if not isinstance(eid, str) or not _OBJECT_ID.fullmatch(eid):
            self._send(400, {"error": "Other"})
        elif not self.server.audit_healthy:
            # Fail closed: without an audit record nothing is cancelled
            self._send(503, {"success": False, "error": "degraded"})
        elif eid == SHARED_EXP_ID:
            self._send(403, {"success": False, "error": "forbidden"})
        elif eid not in experiments:
            # Also the answer for an experiment that belongs to someone else
            self._send(404, {"success": False, "error": "not_found"})
        elif experiments[eid] == "CANCELLED":
            self._send(200, {"success": True, "eid": eid, "outcome": "already_cancelled", "status": "CANCELLED",
                             "job_termination_confirmed": False})
        elif experiments[eid] != "RUNNING":
            self._send(409, {"success": False, "error": "not_cancellable", "status": experiments[eid]})
        else:
            experiments[eid] = "CANCELLED"
            self.server.cancelled.add(eid)
            self._send(202, {"success": True, "eid": eid, "outcome": "cancel_requested", "status": "CANCELLED",
                             "job_termination_confirmed": False})

    def _upload(self, _fields, files):
        if "file" not in files:
            self._send(400, {"message": "File or userToken missing"})
        elif not self.server.audit_healthy:
            self._send(503, {"success": False, "error": "degraded"})
        else:
            filename, content = files["file"]
            digest = hashlib.sha256(content).hexdigest()
            # The same user uploading the same bytes again gets the stored file back
            reuse = digest in self.server.uploads
            if not reuse:
                self.server.uploads[digest] = (self._new_id(), filename, content)
            file_id, stored_name, _ = self.server.uploads[digest]
            self._send(200, {"message": "Reusing file in database!" if reuse else "Upload successful",
                             "fileId": file_id, "fileName": stored_name, "reuse": reuse})

    def _submit(self, fields, files):
        file_id = fields.get("execFileID")
        if not isinstance(file_id, str) or not _OBJECT_ID.fullmatch(file_id) or "file" not in files:
            self._send(400, {"error": "Other"})
        elif not _looks_like_yaml_mapping(files["file"][1]):
            self._send(400, {"error": "Invalid YAML"})
        elif not self.server.audit_healthy:
            self._send(503, {"success": False, "error": "degraded"})
        elif file_id not in [stored[0] for stored in self.server.uploads.values()]:
            self._send(404, {"response": "File not found"})
        else:
            exp_id = self._new_id()
            self.server.experiments[exp_id] = "CREATED"
            self.server.submissions[exp_id] = (file_id, files["file"][1])
            self._send(200, {"success": True, "expId": exp_id})

    def _audit_health(self, token):
        if not isinstance(token, str) or not token:
            self._send(400, {"error": "Other"})
        elif not self.server.audit_healthy:
            self._send(503, {"success": True, "healthy": False})
        elif token != VALID_TOKEN:
            self._send(401, {"success": False, "error": "auth_error"})
        else:
            self._send(200, {"success": True, "healthy": True})

    def _start(self, eid):
        if not _OBJECT_ID.fullmatch(eid):
            self._send(400, {"response": "Invalid experiment ID"})
        elif not self.server.audit_healthy:
            self._send(503, {"success": False, "error": "degraded"})
        elif eid not in self.server.experiments:
            # Also the answer for an experiment that belongs to someone else
            self._send(404, {"response": "Experiment not found"})
        else:
            # Like the real route, this does not look at the current status
            self.server.experiments[eid] = "RUNNING"
            self.server.started.append(eid)
            self._send(200, {"response": "Experiment start requested"})

    def _new_id(self) -> str:
        self.server.next_id += 1
        return f"{self.server.next_id:024x}"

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
    # Experiment id -> status, for every experiment the user owns
    server.experiments = {KNOWN_EXP_ID: "COMPLETED", RUNNING_EXP_ID: "RUNNING"}
    server.cancelled = set()
    # SHA-256 of the content -> (file id, file name, content)
    server.uploads = {}
    # Experiment id -> (file id, experiment YAML bytes)
    server.submissions = {}
    # Experiment ids in the order they were started; an id appears twice if it was started twice
    server.started = []
    server.next_id = 0xc0ffee000000
    # Set to False to make auditHealth report unhealthy and state-changing routes answer 503 "degraded"
    server.audit_healthy = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"
