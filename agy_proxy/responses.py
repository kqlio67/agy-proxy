"""
OpenAI Responses API adapter for Antigravity Proxy.
Provides bidirectional compatibility with OpenAI's newer Responses API (/v1/responses),
used by OpenAI Codex CLI (v0.150+) and modern agent frameworks.
"""

import copy
import json
import logging
import re
import time
import uuid
from typing import Any
from collections.abc import AsyncGenerator

from .models import DEFAULT_MODEL, OpenAIChatRequest, normalize_model_name

logger = logging.getLogger(__name__)


class ResponsesSessionState:
    """Retains accumulated conversation history and options across incremental responses turns."""

    def __init__(
        self,
        response_id: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        instructions: str | None = None,
        model: str | None = None,
        tool_choice: Any = "auto",
        response_format: Any = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        client_metadata: dict[str, Any] | None = None,
    ):
        self.response_id = response_id
        self.messages = messages
        self.tools = tools
        self.instructions = instructions
        self.model = model
        self.tool_choice = tool_choice
        self.response_format = response_format
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.client_metadata = client_metadata or {}
        self.created_at = time.time()


_RESPONSES_CACHE: dict[str, ResponsesSessionState] = {}
_MAX_RESPONSES_CACHE_SIZE = 1000


def get_cached_responses_state(response_id: str | None) -> ResponsesSessionState | None:
    """Retrieves cached session state for a given response_id."""
    if not response_id:
        return None
    return _RESPONSES_CACHE.get(response_id)


def _msg_to_dict(m: Any) -> dict[str, Any]:
    if isinstance(m, dict):
        return dict(m)
    if hasattr(m, "model_dump"):
        return m.model_dump(exclude_none=False)
    if hasattr(m, "dict"):
        return m.dict()
    return dict(m)


def _msg_role(m: Any) -> str:
    if isinstance(m, dict):
        return str(m.get("role", ""))
    return str(getattr(m, "role", ""))


def save_responses_state(
    response_id: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    instructions: str | None = None,
    model: str | None = None,
    tool_choice: Any = "auto",
    response_format: Any = None,
    temperature: float | None = None,
    top_p: float | None = None,
    max_tokens: int | None = None,
    client_metadata: dict[str, Any] | None = None,
) -> None:
    """Saves conversation state for follow-up incremental turns referencing previous_response_id."""
    if not response_id:
        return

    if len(_RESPONSES_CACHE) >= _MAX_RESPONSES_CACHE_SIZE:
        sorted_keys = sorted(_RESPONSES_CACHE.keys(), key=lambda k: _RESPONSES_CACHE[k].created_at)
        for k in sorted_keys[: len(sorted_keys) // 5 + 1]:
            _RESPONSES_CACHE.pop(k, None)

    clean_messages = [_msg_to_dict(m) for m in messages]
    clean_tools = [_msg_to_dict(t) for t in tools] if tools else None

    _RESPONSES_CACHE[response_id] = ResponsesSessionState(
        response_id=response_id,
        messages=copy.deepcopy(clean_messages),
        tools=copy.deepcopy(clean_tools),
        instructions=instructions,
        model=model,
        tool_choice=tool_choice,
        response_format=response_format,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        client_metadata=copy.deepcopy(client_metadata) if client_metadata else None,
    )


def responses_payload_to_openai_chat(payload: dict[str, Any]) -> tuple[OpenAIChatRequest, str]:
    """
    Translates an OpenAI Responses API (/v1/responses) request dictionary
    into an OpenAIChatRequest that the AntigravityClient pipeline understands.
    Returns (chat_request, session_key).
    """
    prev_id = payload.get("previous_response_id")
    prev_state = get_cached_responses_state(prev_id) if prev_id else None

    raw_model = payload.get("model") or (prev_state.model if prev_state else None) or DEFAULT_MODEL
    backend_model = normalize_model_name(raw_model)

    instructions = payload.get("instructions") or (prev_state.instructions if prev_state else None)
    raw_input = payload.get("input", [])

    messages: list[dict[str, Any]] = []

    if prev_state:
        # Reconstruct conversation history from previous response turns
        logger.info(
            "[Responses API] Continuing session from previous_response_id '%s' (%d cached messages)",
            prev_id,
            len(prev_state.messages),
        )
        messages = [copy.deepcopy(m) for m in prev_state.messages]
        if instructions and isinstance(instructions, str) and instructions.strip():
            if messages and _msg_role(messages[0]) == "system":
                if isinstance(messages[0], dict):
                    messages[0]["content"] = instructions.strip()
                else:
                    messages[0].content = instructions.strip()
            else:
                messages.insert(0, {"role": "system", "content": instructions.strip()})
    else:
        # System instructions from Responses API for fresh root turn
        if instructions and isinstance(instructions, str) and instructions.strip():
            messages.append({"role": "system", "content": instructions.strip()})

    converted_tools: list[dict[str, Any]] | None = None

    def _add_tool_definition(t: dict[str, Any]):
        nonlocal converted_tools
        if not isinstance(t, dict):
            return
        if converted_tools is None:
            converted_tools = []
        t_type = t.get("type")
        if t_type == "namespace" and "tools" in t and isinstance(t["tools"], list):
            ns_name = t.get("name", "")
            for sub in t["tools"]:
                if isinstance(sub, dict):
                    sub_name = sub.get("name", "")
                    full_name = f"{ns_name}.{sub_name}" if ns_name and "." not in sub_name else sub_name
                    desc = sub.get("description", "")
                    params = sub.get("parameters") or {"type": "object", "properties": {}}
                    converted_tools.append({
                        "type": "function",
                        "function": {
                            "name": full_name,
                            "description": desc,
                            "parameters": params,
                        },
                    })
        elif t_type == "function":
            if "function" in t and isinstance(t["function"], dict):
                converted_tools.append(t)
            else:
                converted_tools.append({
                    "type": "function",
                    "function": {
                        "name": t.get("name", ""),
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                    },
                })
        elif t_type == "custom":
            converted_tools.append({
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {"type": "object", "properties": {"input": {"type": "string"}}},
                },
            })
        elif "function" in t and isinstance(t["function"], dict):
            converted_tools.append(t)
        elif "name" in t:
            converted_tools.append({
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("parameters") or {"type": "object", "properties": {}},
                },
            })

    # Convert input items
    if isinstance(raw_input, str):
        if raw_input.strip():
            messages.append({"role": "user", "content": raw_input.strip()})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if not isinstance(item, dict):
                if item:
                    messages.append({"role": "user", "content": str(item)})
                continue

            item_type = item.get("type", "message")

            if item_type == "message":
                role = item.get("role", "user")
                content = item.get("content")

                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    text_parts = []
                    for part in content:
                        if isinstance(part, dict):
                            ptype = part.get("type", "")
                            if ptype in ("input_text", "text", "output_text") and "text" in part:
                                text_parts.append(str(part["text"]))
                            elif "text" in part:
                                text_parts.append(str(part["text"]))
                        elif isinstance(part, str):
                            text_parts.append(part)
                    text = "\n".join(text_parts) if text_parts else ""
                else:
                    text = str(content) if content is not None else ""

                messages.append({"role": role, "content": text})

            elif item_type == "additional_tools":
                tools_list = item.get("tools")
                if isinstance(tools_list, list):
                    for t in tools_list:
                        _add_tool_definition(t)
                continue

            elif item_type == "function_call":
                call_id = item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                name = item.get("name", "")
                args = item.get("arguments", "{}")
                if isinstance(args, dict):
                    args = json.dumps(args)
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": str(args),
                        },
                    }],
                })

            elif item_type == "function_call_output":
                call_id = item.get("call_id") or item.get("id", "")
                output = item.get("output", "")
                if isinstance(output, (dict, list)):
                    output = json.dumps(output)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": str(output),
                })

            elif item_type == "custom_tool_call":
                call_id = item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:8]}"
                name = item.get("name", "")
                input_val = item.get("input", "")
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps({"input": str(input_val)}) if not isinstance(input_val, dict) else json.dumps(input_val),
                        },
                    }],
                })

            elif item_type == "custom_tool_call_output":
                call_id = item.get("call_id") or item.get("id", "")
                output = item.get("output", "")
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": str(output),
                })

            else:
                # Direct role/content dictionary fallback
                role = item.get("role", "user")
                content = item.get("content", "")
                if content:
                    messages.append({"role": role, "content": str(content)})

    # Convert tools from payload.get("tools")
    raw_tools = payload.get("tools")
    if raw_tools and isinstance(raw_tools, list):
        for t in raw_tools:
            _add_tool_definition(t)

    # Inherit tools from previous turn if omitted in incremental request
    if converted_tools is None and prev_state and prev_state.tools:
        converted_tools = [copy.deepcopy(t) for t in prev_state.tools]

    tool_choice = payload.get("tool_choice")
    if tool_choice is None:
        tool_choice = prev_state.tool_choice if prev_state else "auto"

    temperature = payload.get("temperature")
    if temperature is None and prev_state:
        temperature = prev_state.temperature

    top_p = payload.get("top_p")
    if top_p is None and prev_state:
        top_p = prev_state.top_p

    max_tokens = payload.get("max_output_tokens") or payload.get("max_tokens")
    if max_tokens is None and prev_state:
        max_tokens = prev_state.max_tokens

    # Format / Structured Outputs
    text_info = payload.get("text")
    text_format = text_info.get("format") if isinstance(text_info, dict) else None
    response_format = payload.get("response_format") or text_format
    if response_format is None and prev_state:
        response_format = prev_state.response_format

    # Reasoning / Thinking parameters
    reasoning_effort = payload.get("reasoning_effort")
    if not reasoning_effort and isinstance(payload.get("reasoning"), dict):
        reasoning_effort = payload["reasoning"].get("effort")
    if reasoning_effort is None and prev_state:
        reasoning_effort = getattr(prev_state, "reasoning_effort", None)

    thinking = payload.get("thinking")
    if thinking is None and prev_state:
        thinking = getattr(prev_state, "thinking", None)

    # Session key derivation
    prompt_cache_key = payload.get("prompt_cache_key")
    client_meta = payload.get("client_metadata") or (prev_state.client_metadata if prev_state else {})
    turn_id = client_meta.get("turn_id") if isinstance(client_meta, dict) else None
    session_id_meta = client_meta.get("session_id") if isinstance(client_meta, dict) else None
    session_key = prompt_cache_key or session_id_meta or turn_id or None

    chat_req = OpenAIChatRequest(
        model=backend_model,
        messages=messages,
        tools=converted_tools,
        tool_choice=tool_choice,
        response_format=response_format,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        stream=bool(payload.get("stream", True)),
        stream_options={"include_usage": True},
        reasoning_effort=reasoning_effort,
        thinking=thinking,
    )

    return chat_req, session_key


def format_sse_event(event: dict[str, Any]) -> str:
    """Formats a dict event into an SSE frame with matching event name."""
    event_type = event.get("type", "response.event")
    data_str = json.dumps(event, ensure_ascii=False)
    return f"event: {event_type}\ndata: {data_str}\n\n"


async def stream_responses_events(
    client: Any,
    chat_req: OpenAIChatRequest,
    session_key: str | None = None,
    specific_account_id: str | None = None,
    client_resp_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """
    Consumes chunks from AntigravityClient's stream_openai_chat and yields
    structured event dictionaries for the OpenAI Responses API.
    """
    resp_id = client_resp_id or f"resp_{uuid.uuid4().hex[:16]}"
    model_name = chat_req.model or DEFAULT_MODEL

    # Check for client warmup / prewarm (generate: false)
    if raw_payload and raw_payload.get("generate") is False:
        save_responses_state(
            response_id=resp_id,
            messages=list(chat_req.messages),
            tools=chat_req.tools,
            instructions=raw_payload.get("instructions"),
            model=chat_req.model,
            tool_choice=chat_req.tool_choice,
            response_format=chat_req.response_format,
            temperature=chat_req.temperature,
            top_p=chat_req.top_p,
            max_tokens=chat_req.max_tokens,
            client_metadata=raw_payload.get("client_metadata"),
        )
        yield {
            "type": "response.created",
            "response": {
                "id": resp_id,
                "object": "response",
                "status": "in_progress",
                "model": model_name,
                "output": [],
                "usage": None,
            },
        }
        yield {
            "type": "response.completed",
            "response": {
                "id": resp_id,
                "object": "response",
                "status": "completed",
                "model": model_name,
                "output": [],
                "usage": {
                    "total_tokens": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                },
            },
        }
        return

    # 1. response.created
    yield {
        "type": "response.created",
        "response": {
            "id": resp_id,
            "object": "response",
            "status": "in_progress",
            "model": model_name,
            "output": [],
            "usage": None,
        },
    }

    reasoning_started = False
    reasoning_done = False
    reasoning_item_id = f"rsn_{uuid.uuid4().hex[:16]}"

    message_started = False
    msg_item_id = f"msg_{uuid.uuid4().hex[:16]}"
    accumulated_text: list[str] = []
    completed_output_items: list[dict[str, Any]] = []
    current_output_index = 0
    accumulated_tool_calls: dict[str, dict[str, Any]] = {}
    total_usage = {"total_tokens": 0, "input_tokens": 0, "output_tokens": 0}

    try:
        async for sse_line in client.stream_openai_chat(
            chat_req,
            session_key=session_key,
            specific_account_id=specific_account_id,
            client_path="/v1/responses",
        ):
            if not sse_line or not sse_line.startswith("data: "):
                continue
            raw_data = sse_line[6:].strip()
            if raw_data == "[DONE]":
                break

            try:
                chunk = json.loads(raw_data)
            except Exception:
                continue

            # Check usage
            usage = chunk.get("usage")
            if usage:
                total_usage["total_tokens"] = usage.get("total_tokens", total_usage["total_tokens"])
                total_usage["input_tokens"] = usage.get("prompt_tokens", total_usage["input_tokens"])
                total_usage["output_tokens"] = usage.get("completion_tokens", total_usage["output_tokens"])

            if "error" in chunk:
                yield {
                    "type": "response.failed",
                    "response": {
                        "id": resp_id,
                        "status": "failed",
                        "error": chunk["error"],
                    },
                }
                return

            choices = chunk.get("choices", [])
            if not choices:
                continue

            delta = choices[0].get("delta", {})
            content_delta = delta.get("content")
            reasoning_delta = delta.get("reasoning_content")
            tool_calls = delta.get("tool_calls")

            # Stream reasoning delta with proper item lifecycle
            if reasoning_delta:
                if not reasoning_started:
                    reasoning_started = True
                    yield {
                        "type": "response.output_item.added",
                        "response_id": resp_id,
                        "output_index": current_output_index,
                        "item": {
                            "id": reasoning_item_id,
                            "type": "reasoning",
                            "status": "in_progress",
                            "summary": [],
                        },
                    }
                yield {
                    "type": "response.reasoning_text.delta",
                    "response_id": resp_id,
                    "item_id": reasoning_item_id,
                    "output_index": current_output_index,
                    "content_index": 0,
                    "delta": reasoning_delta,
                }

            # If message content or tool calls arrive, close the reasoning item first
            if (content_delta or tool_calls) and reasoning_started and not reasoning_done:
                reasoning_done = True
                rsn_item = {
                    "id": reasoning_item_id,
                    "type": "reasoning",
                    "status": "completed",
                    "summary": [],
                }
                yield {
                    "type": "response.output_item.done",
                    "response_id": resp_id,
                    "output_index": current_output_index,
                    "item": rsn_item,
                }
                completed_output_items.append(rsn_item)
                current_output_index += 1

            # Stream text content delta
            if content_delta:
                if not message_started:
                    message_started = True
                    yield {
                        "type": "response.output_item.added",
                        "response_id": resp_id,
                        "output_index": current_output_index,
                        "item": {
                            "id": msg_item_id,
                            "type": "message",
                            "status": "in_progress",
                            "role": "assistant",
                            "content": [],
                        },
                    }
                    yield {
                        "type": "response.content_part.added",
                        "response_id": resp_id,
                        "item_id": msg_item_id,
                        "output_index": current_output_index,
                        "content_index": 0,
                        "part": {
                            "type": "output_text",
                            "text": "",
                        },
                    }

                accumulated_text.append(content_delta)
                yield {
                    "type": "response.output_text.delta",
                    "response_id": resp_id,
                    "item_id": msg_item_id,
                    "output_index": current_output_index,
                    "content_index": 0,
                    "delta": content_delta,
                }

            # Tool calls
            if tool_calls:
                for tc in tool_calls:
                    tc_id = tc.get("id") or f"call_{len(accumulated_tool_calls)}"
                    fn = tc.get("function", {})
                    if tc_id not in accumulated_tool_calls:
                        accumulated_tool_calls[tc_id] = {
                            "id": tc_id,
                            "name": fn.get("name", ""),
                            "arguments": fn.get("arguments", ""),
                        }
                    else:
                        if fn.get("name"):
                            accumulated_tool_calls[tc_id]["name"] = fn["name"]
                        if fn.get("arguments"):
                            accumulated_tool_calls[tc_id]["arguments"] += fn["arguments"]

    except Exception as e:
        logger.error("[Responses API] Streaming error: %s", e, exc_info=True)
        yield {
            "type": "response.failed",
            "response": {
                "id": resp_id,
                "status": "failed",
                "error": {"message": str(e), "type": "server_error"},
            },
        }
        return

    # Close reasoning item if stream ended while reasoning was active
    if reasoning_started and not reasoning_done:
        reasoning_done = True
        rsn_item = {
            "id": reasoning_item_id,
            "type": "reasoning",
            "status": "completed",
            "summary": [],
        }
        yield {
            "type": "response.output_item.done",
            "response_id": resp_id,
            "output_index": current_output_index,
            "item": rsn_item,
        }
        completed_output_items.append(rsn_item)
        current_output_index += 1

    # Finalize message item if text was produced
    if message_started:
        full_text = "".join(accumulated_text)
        if chat_req.response_format and isinstance(chat_req.response_format, dict):
            rf_type = chat_req.response_format.get("type")
            rf_schema = chat_req.response_format.get("schema") or chat_req.response_format.get("json_schema", {}).get("schema")
            if rf_type == "json_schema" and isinstance(rf_schema, dict) and "title" in rf_schema.get("properties", {}):
                cand = full_text.strip()
                is_valid_json = False
                if cand.startswith("{") and cand.endswith("}"):
                    try:
                        p = json.loads(cand)
                        if isinstance(p, dict) and "title" in p:
                            is_valid_json = True
                    except Exception:
                        pass
                if not is_valid_json:
                    clean = cand.strip("\"'").strip()
                    if clean.lower().startswith("title:"):
                        clean = clean[6:].strip()
                    if "```" in clean:
                        clean = re.sub(r"```(?:json)?\s*([\s\S]*?)\s*```", r"\1", clean).strip()
                        try:
                            p = json.loads(clean)
                            if isinstance(p, dict) and "title" in p:
                                clean = str(p["title"])
                        except Exception:
                            pass
                    full_text = json.dumps({"title": clean[:36]}, ensure_ascii=False)
        yield {
            "type": "response.output_text.done",
            "response_id": resp_id,
            "item_id": msg_item_id,
            "output_index": current_output_index,
            "content_index": 0,
            "text": full_text,
        }
        yield {
            "type": "response.content_part.done",
            "response_id": resp_id,
            "item_id": msg_item_id,
            "output_index": current_output_index,
            "content_index": 0,
            "part": {
                "type": "output_text",
                "text": full_text,
            },
        }
        msg_item = {
            "id": msg_item_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": full_text}],
        }
        yield {
            "type": "response.output_item.done",
            "response_id": resp_id,
            "output_index": current_output_index,
            "item": msg_item,
        }
        completed_output_items.append(msg_item)
        current_output_index += 1

    # Finalize tool calls (handling custom freeform tools like apply_patch vs standard function calls)
    for tc in accumulated_tool_calls.values():
        tc_id = tc["id"]
        name = tc["name"]
        args = tc["arguments"]
        is_custom = name == "apply_patch" or name.endswith(".apply_patch") or "apply_patch" in name
        if is_custom:
            raw_input = args
            try:
                parsed_args = json.loads(args)
                if isinstance(parsed_args, dict):
                    if "input" in parsed_args:
                        raw_input = str(parsed_args["input"])
                    elif "patch" in parsed_args:
                        raw_input = str(parsed_args["patch"])
            except Exception:
                pass

            yield {
                "type": "response.output_item.added",
                "response_id": resp_id,
                "output_index": current_output_index,
                "item": {
                    "id": tc_id,
                    "type": "custom_tool_call",
                    "status": "in_progress",
                    "call_id": tc_id,
                    "name": name,
                    "input": "",
                },
            }
            yield {
                "type": "response.custom_tool_call_input.delta",
                "response_id": resp_id,
                "item_id": tc_id,
                "call_id": tc_id,
                "output_index": current_output_index,
                "delta": raw_input,
            }
            yield {
                "type": "response.custom_tool_call_input.done",
                "response_id": resp_id,
                "item_id": tc_id,
                "call_id": tc_id,
                "output_index": current_output_index,
                "input": raw_input,
            }
            tc_item = {
                "id": tc_id,
                "type": "custom_tool_call",
                "status": "completed",
                "call_id": tc_id,
                "name": name,
                "input": raw_input,
            }
            yield {
                "type": "response.output_item.done",
                "response_id": resp_id,
                "output_index": current_output_index,
                "item": tc_item,
            }
            completed_output_items.append(tc_item)
            current_output_index += 1
        else:
            yield {
                "type": "response.output_item.added",
                "response_id": resp_id,
                "output_index": current_output_index,
                "item": {
                    "id": tc_id,
                    "type": "function_call",
                    "status": "in_progress",
                    "call_id": tc_id,
                    "name": name,
                    "arguments": "",
                },
            }
            yield {
                "type": "response.function_call_arguments.delta",
                "response_id": resp_id,
                "item_id": tc_id,
                "output_index": current_output_index,
                "call_id": tc_id,
                "delta": args,
            }
            yield {
                "type": "response.function_call_arguments.done",
                "response_id": resp_id,
                "item_id": tc_id,
                "output_index": current_output_index,
                "call_id": tc_id,
                "arguments": args,
            }
            tc_item = {
                "id": tc_id,
                "type": "function_call",
                "status": "completed",
                "call_id": tc_id,
                "name": name,
                "arguments": args,
            }
            yield {
                "type": "response.output_item.done",
                "response_id": resp_id,
                "output_index": current_output_index,
                "item": tc_item,
            }
            completed_output_items.append(tc_item)
            current_output_index += 1

    # If neither text nor tool calls were produced, produce an empty assistant message
    if not completed_output_items:
        empty_item = {
            "id": msg_item_id,
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": ""}],
        }
        completed_output_items.append(empty_item)

    # Estimate default usage if missing
    if total_usage["total_tokens"] == 0:
        total_usage = {"total_tokens": 100, "input_tokens": 70, "output_tokens": 30}

    input_tokens = total_usage.get("input_tokens", 0)
    output_tokens = total_usage.get("output_tokens", 0)
    total_tokens = total_usage.get("total_tokens", input_tokens + output_tokens)
    cached_tokens = total_usage.get("cached_tokens", 0)
    reasoning_tokens = total_usage.get("reasoning_tokens", 0)

    formatted_usage = {
        "total_tokens": total_tokens,
        "input_tokens": input_tokens,
        "input_tokens_details": {
            "cached_tokens": cached_tokens,
            "cache_write_tokens": 0,
        },
        "output_tokens": output_tokens,
        "output_tokens_details": {
            "reasoning_tokens": reasoning_tokens,
        },
    }

    # Final response.completed event
    yield {
        "type": "response.completed",
        "response": {
            "id": resp_id,
            "object": "response",
            "status": "completed",
            "model": model_name,
            "output": completed_output_items,
            "usage": formatted_usage,
        },
    }

    # Save session state for incremental follow-up requests
    assistant_msg: dict[str, Any] = {"role": "assistant"}
    if accumulated_tool_calls:
        assistant_msg["content"] = "".join(accumulated_text) if accumulated_text else None
        assistant_msg["tool_calls"] = [
            {
                "id": tc["id"],
                "type": "function",
                "function": {
                    "name": tc["name"],
                    "arguments": tc["arguments"],
                },
            }
            for tc in accumulated_tool_calls.values()
        ]
    else:
        assistant_msg["content"] = "".join(accumulated_text)

    all_messages_for_cache = list(chat_req.messages)
    all_messages_for_cache.append(assistant_msg)
    save_responses_state(
        response_id=resp_id,
        messages=all_messages_for_cache,
        tools=chat_req.tools,
        instructions=raw_payload.get("instructions") if raw_payload else None,
        model=chat_req.model,
        tool_choice=chat_req.tool_choice,
        response_format=chat_req.response_format,
        temperature=chat_req.temperature,
        top_p=chat_req.top_p,
        max_tokens=chat_req.max_tokens,
        client_metadata=raw_payload.get("client_metadata") if raw_payload else None,
    )


async def generate_responses_dict(
    client: Any,
    chat_req: OpenAIChatRequest,
    session_key: str | None = None,
    specific_account_id: str | None = None,
    client_resp_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generates non-streaming response dictionary for OpenAI Responses API."""
    resp_id = client_resp_id or f"resp_{uuid.uuid4().hex[:16]}"

    # Check for client warmup / prewarm (generate: false)
    if raw_payload and raw_payload.get("generate") is False:
        save_responses_state(
            response_id=resp_id,
            messages=list(chat_req.messages),
            tools=chat_req.tools,
            instructions=raw_payload.get("instructions"),
            model=chat_req.model,
            tool_choice=chat_req.tool_choice,
            response_format=chat_req.response_format,
            temperature=chat_req.temperature,
            top_p=chat_req.top_p,
            max_tokens=chat_req.max_tokens,
            client_metadata=raw_payload.get("client_metadata"),
        )
        return {
            "id": resp_id,
            "object": "response",
            "status": "completed",
            "model": chat_req.model or DEFAULT_MODEL,
            "output": [],
            "usage": {
                "total_tokens": 0,
                "input_tokens": 0,
                "output_tokens": 0,
            },
        }

    chat_res = await client.generate_openai_chat(
        chat_req,
        session_key=session_key,
        specific_account_id=specific_account_id,
        client_path="/v1/responses",
    )

    choices = chat_res.get("choices", [])
    output_items: list[dict[str, Any]] = []

    if choices:
        msg = choices[0].get("message", {})
        content_text = msg.get("content")
        if content_text:
            if chat_req.response_format and isinstance(chat_req.response_format, dict):
                rf_type = chat_req.response_format.get("type")
                rf_schema = chat_req.response_format.get("schema") or chat_req.response_format.get("json_schema", {}).get("schema")
                if rf_type == "json_schema" and isinstance(rf_schema, dict) and "title" in rf_schema.get("properties", {}):
                    cand = content_text.strip()
                    is_valid = False
                    if cand.startswith("{") and cand.endswith("}"):
                        try:
                            parsed = json.loads(cand)
                            if isinstance(parsed, dict) and "title" in parsed:
                                is_valid = True
                        except Exception:
                            pass
                    if not is_valid:
                        clean = cand.strip("\"'").strip()
                        if clean.lower().startswith("title:"):
                            clean = clean[6:].strip()
                        if "```" in clean:
                            clean = re.sub(r"```(?:json)?\s*([\s\S]*?)\s*```", r"\1", clean).strip()
                            try:
                                p = json.loads(clean)
                                if isinstance(p, dict) and "title" in p:
                                    clean = str(p["title"])
                            except Exception:
                                pass
                        content_text = json.dumps({"title": clean[:36]}, ensure_ascii=False)
            output_items.append({
                "id": f"msg_{uuid.uuid4().hex[:16]}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": content_text}],
            })

        tool_calls = msg.get("tool_calls")
        if tool_calls:
            for tc in tool_calls:
                fn = tc.get("function", {})
                call_id = tc.get("id", f"call_{uuid.uuid4().hex[:8]}")
                fn_name = fn.get("name", "")
                args_val = fn.get("arguments", "{}")
                is_custom = fn_name == "apply_patch" or fn_name.endswith(".apply_patch") or "apply_patch" in fn_name
                if is_custom:
                    raw_input = args_val
                    try:
                        parsed_args = json.loads(args_val) if isinstance(args_val, str) else args_val
                        if isinstance(parsed_args, dict):
                            if "input" in parsed_args:
                                raw_input = str(parsed_args["input"])
                            elif "patch" in parsed_args:
                                raw_input = str(parsed_args["patch"])
                    except Exception:
                        pass
                    output_items.append({
                        "id": call_id,
                        "type": "custom_tool_call",
                        "status": "completed",
                        "call_id": call_id,
                        "name": fn_name,
                        "input": str(raw_input),
                    })
                else:
                    output_items.append({
                        "id": call_id,
                        "type": "function_call",
                        "status": "completed",
                        "call_id": call_id,
                        "name": fn_name,
                        "arguments": args_val if isinstance(args_val, str) else json.dumps(args_val),
                    })

    if not output_items:
        output_items.append({
            "id": f"msg_{uuid.uuid4().hex[:16]}",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": ""}],
        })

    usage_info = chat_res.get("usage", {})
    input_tokens = usage_info.get("prompt_tokens", 0)
    output_tokens = usage_info.get("completion_tokens", 0)
    total_tokens = usage_info.get("total_tokens", input_tokens + output_tokens)
    cached_tokens = (
        usage_info.get("prompt_tokens_details", {}).get("cached_tokens", 0)
        if isinstance(usage_info.get("prompt_tokens_details"), dict)
        else 0
    )
    reasoning_tokens = (
        usage_info.get("completion_tokens_details", {}).get("reasoning_tokens", 0)
        if isinstance(usage_info.get("completion_tokens_details"), dict)
        else 0
    )

    # Save session state for incremental follow-up requests
    assistant_msg: dict[str, Any] = {"role": "assistant"}
    if choices:
        msg_obj = choices[0].get("message", {})
        assistant_msg["content"] = msg_obj.get("content")
        if msg_obj.get("tool_calls"):
            assistant_msg["tool_calls"] = msg_obj.get("tool_calls")
    else:
        assistant_msg["content"] = ""

    all_messages_for_cache = list(chat_req.messages)
    all_messages_for_cache.append(assistant_msg)
    save_responses_state(
        response_id=resp_id,
        messages=all_messages_for_cache,
        tools=chat_req.tools,
        instructions=raw_payload.get("instructions") if raw_payload else None,
        model=chat_req.model,
        tool_choice=chat_req.tool_choice,
        response_format=chat_req.response_format,
        temperature=chat_req.temperature,
        top_p=chat_req.top_p,
        max_tokens=chat_req.max_tokens,
        client_metadata=raw_payload.get("client_metadata") if raw_payload else None,
    )

    return {
        "id": resp_id,
        "object": "response",
        "status": "completed",
        "model": chat_req.model or DEFAULT_MODEL,
        "output": output_items,
        "usage": {
            "total_tokens": total_tokens,
            "input_tokens": input_tokens,
            "input_tokens_details": {
                "cached_tokens": cached_tokens,
                "cache_write_tokens": 0,
            },
            "output_tokens": output_tokens,
            "output_tokens_details": {
                "reasoning_tokens": reasoning_tokens,
            },
        },
    }
