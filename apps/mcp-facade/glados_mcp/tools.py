"""Tool logic: validate arguments, call one route, return only allowlisted fields (I-2, I-3, S-1)."""
import re

from .errors import (AUTH_FAILED, DEGRADED, INVALID_ARGUMENT, NOT_ALLOWED, NOT_CANCELLABLE, NOT_FOUND, UPSTREAM_ERROR,
                     FacadeError, error_result)
from .rest import CANCEL_ROUTE, QUERY_ROUTE, STATUS_ROUTE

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
