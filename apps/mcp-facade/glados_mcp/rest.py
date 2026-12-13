"""The only code that talks to GLADOS and the only place the token is attached (S-3, S-6)."""
import http.client
import json
import secrets
import ssl
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import BinaryIO, NamedTuple

from .download_stream import copy_download
from .errors import AUTH_FAILED, INVALID_ARGUMENT, NOT_FOUND, NOT_LOGGED_IN, UNAVAILABLE, UPSTREAM_ERROR, FacadeError

STATUS_ROUTE = "/api/cli/status"
QUERY_ROUTE = "/api/cli/queryExp"
RESULTS_ROUTE = "/api/cli/downloadResult"
LOGS_ROUTE = "/api/cli/downloadLogs"
ZIP_ROUTE = "/api/cli/downloadZip"
_DOWNLOAD_TYPES = {RESULTS_ROUTE: "text/csv", LOGS_ROUTE: "text/plain", ZIP_ROUTE: "application/zip"}
ALLOWED_ROUTES = frozenset({STATUS_ROUTE, QUERY_ROUTE, *_DOWNLOAD_TYPES})

# JSON routes name the credential `token`; the multipart routes (uploadFile, submitExp) name it `userToken`
JSON_TOKEN_FIELD = "token"
FORM_TOKEN_FIELD = "userToken"
# Fixed marker sent with every state-changing request so the server can tell agent traffic apart (S-8)
AGENT_FIELD = "agent"
AGENT_MARKER = "glados-mcp"
_RESERVED_FIELDS = frozenset({JSON_TOKEN_FIELD, FORM_TOKEN_FIELD, AGENT_FIELD})

MAX_BODY_BYTES = 1_000_000
DEFAULT_TIMEOUT_SECONDS = 10
DEFAULT_MAX_RETRIES = 2
# A state-changing call is sent once unless the tool asks for more: if the response is lost after
# the server acted, a repeat could act a second time (for example create a duplicate experiment)
MUTATING_MAX_RETRIES = 0


class TransportError(Exception):
    """Network-level failure. Deliberately carries no message."""


class UploadFile(NamedTuple):
    """One file part of a multipart request."""
    filename: str
    content: bytes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Returning None makes urllib raise HTTPError for 3xx instead of following it
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=ssl.create_default_context()),
    _NoRedirect,
)


def _quote_header_value(value: str) -> str:
    # Same escaping browsers use for multipart names, so a file name cannot break out of the header
    return value.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")


def encode_multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    """Encode text fields and UploadFile parts. Returns (body, Content-Type). File bytes are not changed (I-2)."""
    text_parts = {name: str(value).encode("utf-8") for name, value in fields.items()}
    contents = list(text_parts.values()) + [upload.content for upload in files.values()]
    boundary = "glados-mcp-" + secrets.token_hex(16)
    # A collision is practically impossible, but a boundary inside a part would corrupt the request
    while any(boundary.encode("ascii") in content for content in contents):
        boundary = "glados-mcp-" + secrets.token_hex(16)

    delimiter = b"--" + boundary.encode("ascii") + b"\r\n"
    chunks = []
    for name, value in text_parts.items():
        header = f'Content-Disposition: form-data; name="{_quote_header_value(name)}"\r\n\r\n'
        chunks += [delimiter, header.encode("utf-8"), value, b"\r\n"]
    for name, upload in files.items():
        header = (f'Content-Disposition: form-data; name="{_quote_header_value(name)}"; '
                  f'filename="{_quote_header_value(upload.filename)}"\r\n'
                  "Content-Type: application/octet-stream\r\n\r\n")
        chunks += [delimiter, header.encode("utf-8"), upload.content, b"\r\n"]
    chunks.append(b"--" + boundary.encode("ascii") + b"--\r\n")
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def urllib_transport(url: str, payload: dict, timeout: float, files: dict | None = None):
    """POST with verified TLS and no redirects or proxies. Returns (status, body bytes).

    Sends JSON, or a multipart form when `files` is given.
    """
    if files is None:
        data, content_type = json.dumps(payload).encode("utf-8"), "application/json"
    else:
        data, content_type = encode_multipart(payload, files)
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": content_type, "Accept": "application/json"},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_BODY_BYTES)
    except urllib.error.HTTPError as err:
        with err:
            return err.code, err.read(MAX_BODY_BYTES)
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        raise TransportError() from None


class GladosClient:
    def __init__(self, base_url: str, token_loader, *, transport=urllib_transport,
                 timeout: float = DEFAULT_TIMEOUT_SECONDS, max_retries: int = DEFAULT_MAX_RETRIES):
        self._base_url = base_url
        self._token_loader = token_loader
        self._transport = transport
        self._timeout = timeout
        self._max_retries = max_retries

    def check_released_content(self, data: bytes) -> None:
        """Keep a local artifact containing the current credential out of MCP responses."""
        token = self._token_loader()
        if token and token.encode("utf-8") in data:
            raise FacadeError(UPSTREAM_ERROR)

    def _authenticated_fields(self, fields, token_field):
        token = self._token_loader()
        if not token:
            raise FacadeError(NOT_LOGGED_IN)
        # A caller cannot override credentials or the agent marker.
        payload = {key: value for key, value in (fields or {}).items() if key not in _RESERVED_FIELDS}
        payload[token_field] = token
        return token, payload

    def download(self, route: str, fields: dict, check_size: Callable[[int], None],
                 open_destination: Callable[[], AbstractContextManager[BinaryIO]]) -> int:
        """Download a raw artifact in one POST. The caller publishes the temporary file only on success."""
        if route not in _DOWNLOAD_TYPES:
            raise FacadeError(INVALID_ARGUMENT)
        token, payload = self._authenticated_fields(fields, JSON_TOKEN_FIELD)
        media_type = _DOWNLOAD_TYPES[route]
        request = urllib.request.Request(
            self._base_url + route, method="POST", data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": media_type, "Accept-Encoding": "identity"},
        )
        try:
            response = _OPENER.open(request, timeout=self._timeout)
        except urllib.error.HTTPError as err:
            # Error bodies can contain upstream details. Only the HTTP status crosses this boundary.
            with err:
                code = {401: AUTH_FAILED, 404: NOT_FOUND}.get(err.code, UPSTREAM_ERROR)
                raise FacadeError(code) from None
        except (OSError, http.client.HTTPException):
            raise FacadeError(UNAVAILABLE) from None

        with response:
            return copy_download(response, media_type, check_size, token.encode("utf-8"), open_destination)

    def request(self, route: str, fields: dict | None = None, *,  # pylint: disable=too-many-arguments
                files: dict | None = None, mutating: bool = False,
                max_retries: int | None = None, timeout: float | None = None) -> tuple[int, dict | None]:
        """Make exactly one logical call to `route` (I-1). Returns (HTTP status, parsed JSON object or None).

        The caller maps the status and the body's error code to a facade error code. Only 401 is
        mapped here, because it means the same thing on every route. `files` (name -> UploadFile)
        makes the request a multipart form. `mutating` adds the agent marker and turns retries off;
        a mutating call that is safe to repeat can pass its own `max_retries`.
        """
        if route not in ALLOWED_ROUTES or route in _DOWNLOAD_TYPES:
            raise FacadeError(INVALID_ARGUMENT)
        # A file part with a reserved name would put a second credential or marker field on the wire
        if files is not None and not _RESERVED_FIELDS.isdisjoint(files):
            raise FacadeError(INVALID_ARGUMENT)
        token, payload = self._authenticated_fields(fields, JSON_TOKEN_FIELD if files is None else FORM_TOKEN_FIELD)
        if mutating:
            payload[AGENT_FIELD] = AGENT_MARKER
        url = self._base_url + route
        extra = {} if files is None else {"files": files}
        if max_retries is None:
            max_retries = MUTATING_MAX_RETRIES if mutating else self._max_retries
        attempts = max_retries + 1

        # Retry only transport failures; an HTTP response of any status is final
        for attempt in range(attempts):
            try:
                status, body = self._transport(url, payload, self._timeout if timeout is None else timeout, **extra)
                break
            except TransportError:
                if attempt == attempts - 1:
                    raise FacadeError(UNAVAILABLE) from None
        # Fail closed if upstream ever echoes the credential back (S-3)
        if token.encode("utf-8") in body:
            raise FacadeError(UPSTREAM_ERROR)
        if status == 401:
            raise FacadeError(AUTH_FAILED)
        return status, _parse_json_object(body)

    def post(self, route: str, fields: dict) -> dict:
        """Call a read route and return the parsed JSON object of a 200 response."""
        status, parsed = self.request(route, fields)
        if status == 403:
            raise FacadeError(AUTH_FAILED)
        if status == 400:
            raise FacadeError(INVALID_ARGUMENT)
        if status != 200 or parsed is None:
            raise FacadeError(UPSTREAM_ERROR)
        return parsed


def _parse_json_object(body: bytes) -> dict | None:
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None
