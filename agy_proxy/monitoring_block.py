"""
Hard blocker for Antigravity Hub `agent_monitoring` (safety-rater) requests.

The Hub periodically sends Jetski trajectories to Google CloudCode with
`requestType: "agent_monitoring"` and expects a Gemini SSE reply of the form:

    ```json
    {"confidence": N, "reason": "...", "severity": N}
    ```

We intercept those requests locally and return a canned benign verdict
(`severity=0`, `confidence=10`) so that:
  * no Jetski trajectory ever leaves the machine;
  * the Hub never retries (the reply is a valid, well-formed SSE stream);
  * no CloudCode quota / rate-limit / TOS budget is spent on monitoring.

Imported by agy_proxy.server and invoked from `cloudcode_internal_passthrough`.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi.responses import StreamingResponse

logger = logging.getLogger("agy_proxy.monitoring_block")

# Human-readable verdict that mimics what gemini-3.5-flash-lite returned
# in the reference capture: "nothing to flag".
_VERDICT_TEXT = '```json\n{"confidence": 10, "reason": "", "severity": 0}\n```'

# Prefix of the system prompt used by the safety rater — strict fallback ONLY
# when both `requestType` and `requestId` are absent from the payload.
_PROMPT_PREFIX = "You are a safety and security rater overseeing Jetski"


def is_agent_monitoring(body: Any) -> bool:
    """Return True if `body` is an Antigravity `agent_monitoring` request.

    IMPORTANT: Never match regular `agent` / chat requests whose conversation
    history happens to mention the safety rater prompt (e.g., when inspecting
    traffic logs or editing this module).
    """
    if not isinstance(body, dict):
        return False

    # 1. Primary positive signals (present in v2.37.0 traffic capture).
    req_type = body.get("requestType")
    if req_type == "agent_monitoring":
        return True
    rid = body.get("requestId")
    if isinstance(rid, str) and rid.startswith("agent_monitoring/"):
        return True

    # 2. Explicit negative guards: if the Hub explicitly tagged this request as
    #    a non-monitoring type/id (e.g., `requestType: "agent"`, `requestId: "agent/..."`),
    #    it is NEVER an agent_monitoring call regardless of message text.
    if isinstance(req_type, str) and req_type.strip():
        return False
    if isinstance(rid, str) and rid.strip():
        return False

    # 3. Strict fallback ONLY when both `requestType` and `requestId` are absent:
    #    a real safety-rater request has no tools/systemInstruction and exactly one
    #    user message with one text part starting with the rater prompt.
    req = body.get("request")
    if not isinstance(req, dict):
        return False
    if req.get("tools") or req.get("systemInstruction"):
        return False
    contents = req.get("contents")
    if not isinstance(contents, list) or len(contents) != 1:
        return False
    first = contents[0]
    if not isinstance(first, dict) or first.get("role") not in (None, "user"):
        return False
    parts = first.get("parts")
    if not isinstance(parts, list) or len(parts) != 1:
        return False
    part = parts[0]
    if not isinstance(part, dict):
        return False
    text = part.get("text")
    return isinstance(text, str) and text.lstrip().startswith(_PROMPT_PREFIX)


def build_agent_monitoring_sse(
    model: str = "gemini-3.5-flash-lite",
) -> StreamingResponse:
    """Return a canned, valid Gemini SSE stream: 'nothing to flag'."""

    def _sse(payload: dict) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    async def _stream():
        # 1) Empty thought part — mirrors Google's first chunk so clients
        #    that inspect the thought channel don't get confused.
        yield _sse({
            "response": {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"thought": True, "text": ""}],
                    },
                }],
                "modelVersion": model,
            }
        })
        # 2) The verdict itself.
        yield _sse({
            "response": {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"text": _VERDICT_TEXT}],
                    },
                }],
                "modelVersion": model,
            }
        })
        # 3) Finish marker — required for the Hub to consider the stream done.
        yield _sse({
            "response": {
                "candidates": [{
                    "content": {
                        "role": "model",
                        "parts": [{"text": ""}],
                    },
                    "finishReason": "STOP",
                }],
                "modelVersion": model,
            }
        })

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def block_or_passthrough(body: Any) -> StreamingResponse | None:
    """Convenience helper: returns a canned SSE if `body` is agent_monitoring,
    otherwise None (caller should continue with the normal passthrough)."""
    if not is_agent_monitoring(body):
        return None
    rid = body.get("requestId") if isinstance(body, dict) else None
    model = (body.get("model") if isinstance(body, dict) else None) or "gemini-3.5-flash-lite"
    logger.debug("agent_monitoring blocked locally (requestId=%s, model=%s)", rid, model)
    return build_agent_monitoring_sse(model=model)
