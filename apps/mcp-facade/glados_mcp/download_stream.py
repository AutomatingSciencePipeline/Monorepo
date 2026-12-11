"""Validate an HTTP artifact response and copy its body without exposing it to the agent."""
import http.client

from .errors import UNAVAILABLE, UPSTREAM_ERROR, FacadeError


_CHUNK_BYTES = 64 * 1024


def _expected_length(response, media_type: str) -> int:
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
        return int(digits.lstrip("0") or "0")
    except ValueError:
        raise FacadeError(UPSTREAM_ERROR) from None


def copy_download(response, media_type, check_size, credential, open_destination) -> int:
    """Validate the headers and clear the size check before reading or saving any file content."""
    expected = _expected_length(response, media_type)
    check_size(expected)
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
            window = overlap + chunk
            if received > expected or credential in window:
                raise FacadeError(UPSTREAM_ERROR)
            overlap = window[-overlap_size:] if overlap_size else b""
            if output.write(chunk) != len(chunk):
                raise FacadeError(UPSTREAM_ERROR)
        if received != expected:
            raise FacadeError(UPSTREAM_ERROR)
    return received
