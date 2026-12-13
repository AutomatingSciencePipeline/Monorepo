"""Ask the MCP host for per-file download approval after validating the response headers."""
from anyio import from_thread
from mcp.server.mcpserver import Context
from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
from mcp_types.version import is_version_at_least

from .errors import CONFIRMATION_REQUIRED, DOWNLOAD_CANCELLED, FacadeError

_FORM = {
    "type": "object",
    "properties": {"proceed": {"type": "boolean", "title": "Download this file?", "default": False}},
    "required": ["proceed"],
}


def _approved(reply) -> bool:
    return (isinstance(reply, ElicitResult) and reply.action == "accept"
            and (reply.content or {}).get("proceed") is True)


class DownloadConfirmation:
    """Keep the prompt and its response scoped to one tool invocation."""

    def __init__(self, ctx: Context, threshold: int, tool: str, exp_id: str):
        self.ctx = ctx
        self.threshold = threshold
        self.artifact = tool.removeprefix("fetch_")
        self.exp_id = exp_id
        self.pending: InputRequiredResult | None = None
        self.warning = ""

    @property
    def cancelled(self) -> bool:
        reply = (self.ctx.input_responses or {}).get("download")
        return self.ctx.request_state is not None and reply is not None and not _approved(reply)

    def check_size(self, size: int) -> None:
        if size <= self.threshold:
            return

        self.warning = f"This is a large file ({size / 1_000_000:,.1f} MB)."
        caps = self.ctx.client_capabilities
        elicitation = caps.elicitation if caps else None
        if elicitation is None or (elicitation.form is None and elicitation.url is not None):
            raise FacadeError(CONFIRMATION_REQUIRED)

        message = (f"{self.warning} Would you like to proceed with the download?\n\n"
                   f"{self.artifact.capitalize()} for experiment {self.exp_id} ({size:,} bytes)")
        if self.ctx.protocol_version and is_version_at_least(self.ctx.protocol_version, "2026-07-28"):
            # The SDK seals this state between calls. Recheck the authorized response's size on every retry.
            state = f"{self.artifact}:{self.exp_id}:{size}"
            if self.ctx.request_state == state and _approved((self.ctx.input_responses or {}).get("download")):
                return
            self.pending = InputRequiredResult(
                input_requests={"download": ElicitRequest(params=ElicitRequestFormParams(
                    message=message, requested_schema=_FORM))},
                request_state=state,
            )
            raise FacadeError(CONFIRMATION_REQUIRED)

        # Sync MCP handlers run in an AnyIO worker. Ask on the host event loop before reading the response.
        try:
            reply = from_thread.run(self.ctx.session.elicit_form, message, _FORM, self.ctx.request_id)
        except Exception:  # pylint: disable=broad-exception-caught
            raise FacadeError(CONFIRMATION_REQUIRED) from None
        if not _approved(reply):
            raise FacadeError(DOWNLOAD_CANCELLED)
