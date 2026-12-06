"""Validate an HTTP artifact response and copy its body without exposing it to the agent."""
import http.client

from .errors import TOO_LARGE, UNAVAILABLE, UPSTREAM_ERROR, FacadeError


_CHUNK_BYTES = 64 * 1024


def _expected_length(response, media_type: str, limit: int) -> int:
    headers = response.headers
    types = headers.get_all("Content-Type", [])
    if response.status != 200 or len(types) != 1 or types[0].partition(";")[0].strip().lower() != media_type:
        raise FacadeError(UPSTREAM_ERROR)
    encodings = headers.get_all("Content-Encoding", [])
    if "Transfer-Encoding" in headers or any(value.strip().lower() != "identity" for value in encodings):
        raise FacadeError(UPSTREAM_ERROR)
    lengths = headers.get_all("Content-Length", [])
    if len(lengths) != 1:
        raise FacadeError(UPSTREAM_ERROR)
    digits = lengths[0].strip(" \t")
    if not digits.isascii() or not digits.isdecimal():
        raise FacadeError(UPSTREAM_ERROR)
    # Very long numeric headers can exceed Python's integer-conversion limit.
    try:
        size = int(digits.lstrip("0") or "0")
    except ValueError:
        raise FacadeError(TOO_LARGE) from None
    if size > limit:
        raise FacadeError(TOO_LARGE)
    return size


def copy_download(response, media_type, max_bytes, credential, open_destination) -> int:
    """Check headers before opening a file. Read failures never include upstream exception text."""
    expected = _expected_length(response, media_type, max_bytes)
    received = 0
    # Preserve enough of the previous chunk to detect a credential split at any boundary.
    overlap_size = len(credential) - 1
    overlap = b""
    with open_destination() as output:
        while True:
            try:
                chunk = response.read(_CHUNK_BYTES)
            except (http.client.HTTPException, OSError):
                raise FacadeError(UNAVAILABLE) from None
            if not chunk:
                break
            received += len(chunk)
            if received > max_bytes:
                raise FacadeError(TOO_LARGE)
            window = overlap + chunk
            if received > expected or credential in window:
                raise FacadeError(UPSTREAM_ERROR)
            overlap = window[-overlap_size:] if overlap_size else b""
            if output.write(chunk) != len(chunk):
                raise FacadeError(UPSTREAM_ERROR)
        if received != expected:
            raise FacadeError(UPSTREAM_ERROR)
    return received
