"""Tool logic: validate arguments, call one route, return only allowlisted fields (I-2, I-3, S-1)."""
import re

from . import outbox
from .errors import (AUTH_FAILED, BUNDLE_INVALID, DEGRADED, INVALID_ARGUMENT, NOT_ALLOWED, NOT_CANCELLABLE, NOT_FOUND,
                     TOO_LARGE, UPSTREAM_ERROR, FacadeError, error_result)
from .rest import AUDIT_HEALTH_ROUTE, CANCEL_ROUTE, QUERY_ROUTE, STATUS_ROUTE, SUBMIT_ROUTE, UPLOAD_ROUTE, UploadFile, start_route

EXP_ID_PATTERN = re.compile(r"[0-9a-f]{24}")
MAX_TITLE_LENGTH = 200

# Every field below was argued LOW sensitivity. Anything not listed is dropped (agentic plan 5.2).
# `tags` is left out on purpose: nothing needs it yet.
STATUS_FIELDS = ("status", "current_permutation", "total_permutations")
EXPERIMENT_FIELDS = ("id", "name", "status", "started_on", "current_permutation", "total_permutations")
# `status` is the experiment status after the cancel. `outcome` is checked against CANCEL_OUTCOMES instead.
CANCEL_FIELDS = ("status",)
CANCEL_OUTCOMES = frozenset({"cancel_requested", "already_cancelled"})
# Deleting the Kubernetes Job can take longer than a read
CANCEL_TIMEOUT_SECONDS = 30
# Write requests are not retried by default. A cancel is safe to repeat once after a transport
# failure: if the first request did reach the server, the second one answers "already_cancelled"
CANCEL_MAX_RETRIES = 1
# An executable can be tens of megabytes on a slow link
UPLOAD_TIMEOUT_SECONDS = 120
SUBMIT_TIMEOUT_SECONDS = 30
START_TIMEOUT_SECONDS = 30

_UPSTREAM_ERRORS = {"not_found": NOT_FOUND, "auth_error": AUTH_FAILED}
# backend_error and status_update_failed are left out on purpose: they stay UPSTREAM_ERROR
_CANCEL_ERRORS = {"not_found": NOT_FOUND, "forbidden": NOT_ALLOWED, "not_cancellable": NOT_CANCELLABLE,
                  "degraded": DEGRADED}
_SCALAR_TYPES = (str, int, float, bool)


def _pick(source: dict, fields) -> dict:
    """Copy allowlisted scalar fields that are present. Never adds or changes values (I-3)."""
    return {key: source[key] for key in fields if key in source and isinstance(source[key], _SCALAR_TYPES)}


def _upstream_failure(body: dict, known_errors=None) -> dict:
    """Map the upstream error code through a fixed table. Unknown codes and any other text become UPSTREAM_ERROR."""
    error = body.get("error")
    known_errors = _UPSTREAM_ERRORS if known_errors is None else known_errors
    return error_result(known_errors.get(error, UPSTREAM_ERROR) if isinstance(error, str) else UPSTREAM_ERROR)


def get_experiment_status(client, exp_id) -> dict:
    if not isinstance(exp_id, str) or not EXP_ID_PATTERN.fullmatch(exp_id):
        return error_result(INVALID_ARGUMENT)
    try:
        body = client.post(STATUS_ROUTE, {"eid": exp_id})
    except FacadeError as err:
        return error_result(err.code)
    if body.get("success") is not True:
        return _upstream_failure(body)
    result = {"ok": True}
    result.update(_pick(body, STATUS_FIELDS))
    return result


def list_experiments(client, title) -> dict:
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_LENGTH:
        return error_result(INVALID_ARGUMENT)
    try:
        body = client.post(QUERY_ROUTE, {"exp_title": title})
    except FacadeError as err:
        return error_result(err.code)
    if body.get("success") is not True:
        return _upstream_failure(body)
    matches = body.get("matches")
    if not isinstance(matches, list):
        return error_result(UPSTREAM_ERROR)
    experiments = [_pick(match, EXPERIMENT_FIELDS) for match in matches if isinstance(match, dict)]
    return {"ok": True, "experiments": experiments}


def cancel_experiment(client, exp_id) -> dict:
    """Ask GLADOS to cancel one of the user's own running experiments."""
    if not isinstance(exp_id, str) or not EXP_ID_PATTERN.fullmatch(exp_id):
        return error_result(INVALID_ARGUMENT)
    try:
        status, body = client.request(CANCEL_ROUTE, {"eid": exp_id}, mutating=True,
                                      max_retries=CANCEL_MAX_RETRIES, timeout=CANCEL_TIMEOUT_SECONDS)
    except FacadeError as err:
        return error_result(err.code)
    if status == 400:
        return error_result(INVALID_ARGUMENT)
    if body is None:
        return error_result(UPSTREAM_ERROR)
    # 202 means Kubernetes accepted the Job deletion; 200 means the experiment was already cancelled
    if status not in (200, 202) or body.get("success") is not True:
        return _upstream_failure(body, _CANCEL_ERRORS)
    outcome = body.get("outcome")
    if not isinstance(outcome, str) or outcome not in CANCEL_OUTCOMES:
        return error_result(UPSTREAM_ERROR)
    result = {"ok": True, "outcome": outcome}
    result.update(_pick(body, CANCEL_FIELDS))
    return result


def _write_failure(status: int, body, by_status: dict) -> dict:
    """Map a failed upload or submit. These routes do not have a uniform error body, so the status decides."""
    # A plain 503 from a proxy is not the audit log being down; only the fixed code means that
    if status == 503 and isinstance(body, dict) and body.get("error") == "degraded":
        return error_result(DEGRADED)
    return error_result(by_status.get(status, UPSTREAM_ERROR))


def upload_bundle_file(client, outbox_dir, bundle) -> dict:
    """Upload the executable of an outbox bundle. Returns the file id that submit_experiment needs."""
    try:
        resolved = outbox.resolve_bundle(outbox_dir, bundle)
        content = outbox.read_bounded(resolved.executable, outbox.MAX_EXECUTABLE_BYTES)
        # One retry is safe: GLADOS answers a repeated upload of the same bytes with the stored file
        status, body = client.request(UPLOAD_ROUTE, files={"file": UploadFile(resolved.executable.name, content)},
                                      mutating=True, max_retries=1, timeout=UPLOAD_TIMEOUT_SECONDS)
    except FacadeError as err:
        return error_result(err.code)
    if status != 200 or body is None:
        return _write_failure(status, body, {400: INVALID_ARGUMENT, 413: TOO_LARGE})
    file_id = body.get("fileId")
    if not isinstance(file_id, str) or not EXP_ID_PATTERN.fullmatch(file_id):
        return error_result(UPSTREAM_ERROR)
    result = {"ok": True, "file_id": file_id}
    # `reused` is true when GLADOS already had these exact bytes from this user
    if isinstance(body.get("reuse"), bool):
        result["reused"] = body["reuse"]
    return result


def submit_experiment(client, outbox_dir, bundle, file_id) -> dict:
    """Create an experiment from the bundle's experiment.yaml and a file id from upload_bundle_file."""
    if not isinstance(file_id, str) or not EXP_ID_PATTERN.fullmatch(file_id):
        return error_result(INVALID_ARGUMENT)
    try:
        resolved = outbox.resolve_bundle(outbox_dir, bundle)
        content = outbox.read_bounded(resolved.experiment_file, outbox.MAX_EXPERIMENT_FILE_BYTES)
        # Never retried: a request that reached GLADOS before the connection failed has already
        # created an experiment, and sending it again would create a second one
        status, body = client.request(SUBMIT_ROUTE, {"execFileID": file_id},
                                      files={"file": UploadFile(outbox.EXPERIMENT_FILE_NAME, content)},
                                      mutating=True, max_retries=0, timeout=SUBMIT_TIMEOUT_SECONDS)
    except FacadeError as err:
        return error_result(err.code)
    if status == 400 and isinstance(body, dict) and body.get("error") == "Invalid YAML":
        return error_result(BUNDLE_INVALID)
    if status != 200 or body is None or body.get("success") is not True:
        # 404 means the file id is unknown or belongs to another user
        return _write_failure(status, body, {400: INVALID_ARGUMENT, 404: NOT_FOUND, 413: TOO_LARGE})
    exp_id = body.get("expId")
    if not isinstance(exp_id, str) or not EXP_ID_PATTERN.fullmatch(exp_id):
        return error_result(UPSTREAM_ERROR)
    return {"ok": True, "exp_id": exp_id}


def start_experiment(client, exp_id) -> dict:
    """Ask GLADOS to run an experiment that submit_experiment created."""
    if not isinstance(exp_id, str) or not EXP_ID_PATTERN.fullmatch(exp_id):
        return error_result(INVALID_ARGUMENT)
    try:
        # Never retried: GLADOS does not check whether the experiment was already started, so a
        # retry after a lost response could run it twice
        status, body = client.request(start_route(exp_id), mutating=True, max_retries=0,
                                      timeout=START_TIMEOUT_SECONDS)
    except FacadeError as err:
        return error_result(err.code)
    if status != 200 or body is None:
        # 404 means the experiment is unknown or belongs to another user
        return _write_failure(status, body, {400: INVALID_ARGUMENT, 404: NOT_FOUND})
    # The body is a fixed sentence for people; nothing in it is passed on
    return {"ok": True}


def audit_health_refusal(client) -> str | None:
    """Ask GLADOS whether it can write its agent audit log (S-8, plan 4.2).

    Returns None when it can, so the state-changing tool may run, and otherwise the error code to
    refuse the tool with. Only an explicit `healthy: true` counts: any other answer, including a
    status this facade does not know, is treated as the audit log being down (fail closed, 5.5).
    """
    try:
        # Sent without the agent marker: the check changes nothing, and GLADOS answers it the same way
        status, body = client.request(AUDIT_HEALTH_ROUTE)
    except FacadeError as err:
        return err.code
    if status == 200 and isinstance(body, dict) and body.get("healthy") is True:
        return None
    return DEGRADED
