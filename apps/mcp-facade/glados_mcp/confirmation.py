"""Ask the MCP host for approval scoped to a single download or released-file read."""
from typing import Literal

from anyio import from_thread
from mcp.server.mcpserver import Context
from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
from mcp_types.version import is_version_at_least

from .errors import CONFIRMATION_REQUIRED, DOWNLOAD_CANCELLED, READ_CANCELLED, FacadeError


def _approved(reply) -> bool:
    return (isinstance(reply, ElicitResult) and reply.action == "accept"
            and (reply.content or {}).get("proceed") is True)


class FileConfirmation:
    """Support both in-call elicitation and the MCP multi-round protocol."""

    def __init__(self, ctx: Context, action: Literal["download", "read"]):
        self.ctx = ctx
        self.action = action
        self.pending: InputRequiredResult | None = None

    @property
    def cancelled(self) -> bool:
        reply = (self.ctx.input_responses or {}).get(self.action)
        return self.ctx.request_state is not None and reply is not None and not _approved(reply)

    def require(self, message: str, state: str) -> None:
        caps = self.ctx.client_capabilities
        elicitation = caps.elicitation if caps else None
        if elicitation is None or (elicitation.form is None and elicitation.url is not None):
            raise FacadeError(CONFIRMATION_REQUIRED)

        title = "Download this file?" if self.action == "download" else "Send this file to your AI provider?"
        form = {
            "type": "object",
            "properties": {"proceed": {"type": "boolean", "title": title, "default": False}},
            "required": ["proceed"],
        }
        if self.ctx.protocol_version and is_version_at_least(self.ctx.protocol_version, "2026-07-28"):
            # The SDK seals the state. A download approval cannot authorize a read.
            state = f"{self.action}:{state}"
            if self.ctx.request_state == state and _approved((self.ctx.input_responses or {}).get(self.action)):
                return
            self.pending = InputRequiredResult(
                input_requests={self.action: ElicitRequest(params=ElicitRequestFormParams(
                    message=message, requested_schema=form))},
                request_state=state,
            )
            raise FacadeError(CONFIRMATION_REQUIRED)

        # Sync MCP handlers run in an AnyIO worker. Ask on the host event loop before reading the response.
        try:
            reply = from_thread.run(self.ctx.session.elicit_form, message, form, self.ctx.request_id)
        except Exception:  # pylint: disable=broad-exception-caught
            raise FacadeError(CONFIRMATION_REQUIRED) from None
        if not _approved(reply):
            raise FacadeError(DOWNLOAD_CANCELLED if self.action == "download" else READ_CANCELLED)


class DownloadConfirmation(FileConfirmation):
    def __init__(self, ctx: Context, threshold: int, tool: str, exp_id: str):
        super().__init__(ctx, "download")
        self.threshold = threshold
        self.artifact = tool.removeprefix("fetch_")
        self.exp_id = exp_id
        self.warning = ""

    def check_size(self, size: int) -> None:
        if size > self.threshold:
            self.warning = f"This is a large file ({size / 1_000_000:,.1f} MB)."
            self.require(
                f"{self.warning} Would you like to proceed with the download?\n\n"
                f"{self.artifact.capitalize()} for experiment {self.exp_id} ({size:,} bytes)",
                f"{self.artifact}:{self.exp_id}:{size}",
            )
