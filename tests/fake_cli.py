"""Offline ACP fixture. Never connects to a service or accesses credentials."""

import json
import os
import sys
import time

# Windows 上 Python 默认 cp1252 会污染插件写入的 UTF-8 JSON-RPC：试验夹具强制 UTF-8。
for _stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, OSError, ValueError):
        pass

scenario = sys.argv[1]
variant_models = ("gemini-3.8-flash", "gemini-4-hydrogen")
variant_efforts = ("low", "medium", "high", "xhigh")
model = variant_models[0] if scenario == "variant-catalog" else "gemini-test"
effort = "low"
prompt_seq = 0
_test_log = os.environ.get("AGY_TEST_LOG")
resume_mode = os.environ.get("FAKE_CLI_RESUME_MODE")


def record(event, **fields):
    if not _test_log:
        return
    with open(_test_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": event, **fields}) + "\n")


def config():
    models = [
        {"value": "gemini-test", "name": "Gemini Test"},
        {"value": "opaque-id", "name": "Gemini Other"},
        {"value": "other", "name": "Not supported"},
    ]
    efforts = ("low", "high") if model == "gemini-test" else ("medium",)
    if scenario == "variant-catalog":
        models = [{"value": value, "name": value} for value in variant_models]
        efforts = variant_efforts if model == variant_models[1] else variant_efforts[:-1]
    return {
        "configOptions": [
            {
                "id": "model",
                "currentValue": model,
                "options": models,
            },
            {
                "id": "thought_level",
                "currentValue": effort,
                "options": [
                    {"value": value, "name": value}
                    for value in efforts
                ],
            },
        ]
    }


def active_scenario():
    path = os.environ.get("AGY_SCENARIO_FILE")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            text = fh.read().strip()
        if text:
            return text
    return scenario


def send(obj):
    print(json.dumps({"jsonrpc": "2.0", **obj}), flush=True)


def native_tool(name, index, mode):
    """Simulate ACP 1.6.5. Only the selected allow_once branch simulates work."""
    kind, args = {
        "run_command": ("execute", {"CommandLine": "synthetic", "WaitMsBeforeAsync": 10,
                                    "toolSummary": "fixture"}),
        "write_file": ("edit", {"Path": "fixture.txt", "Content": "synthetic"}),
        "invoke_subagent": ("other", {"task": "synthetic"}),
        "future_exec_tool": ("execute", {"version": 2}),
    }[name]
    call = {"toolCallId": f"native-{prompt_seq}-{index}", "name": name, "kind": kind,
            "args": args, "rawInput": args}
    # Keep alternate IDs in the session reuse tests to check selection by kind.
    allow = "once" if mode in {"native-chain", "native-replay"} else "allow"

    def update(status, *, initial=False, **extra):
        frame = {**call, "sessionUpdate": "tool_call" if initial else "tool_call_update",
                 "status": status, **extra}
        send({"method": "session/update", "params": {"sessionId": "fake-session", "update": frame}})

    def permission(frame, expected):
        send({"id": "712", "method": "session/request_permission", "params": {
            "sessionId": "fake-session", "toolCall": frame,
            "options": [{"optionId": allow, "kind": "allow_once", "name": "Allow"},
                        {"optionId": "deny", "kind": "reject_once", "name": "Deny"}]}})
        reply = json.loads(next(sys.stdin))
        decision = reply["result"]["outcome"]
        if reply["id"] != "712" or decision != expected:
            raise SystemExit(24)
        record("native_permission", outcome=decision.get("optionId", decision["outcome"]))
        return decision

    subagent = mode.startswith("native-subagent-")
    if mode == "native-preview" or subagent:
        update("in_progress", initial=True, args={}, rawInput={})
    else:
        update("in_progress", initial=True)
    update("in_progress" if subagent else "pending")
    if mode == "native-subagent-completed":
        update("completed", rawOutput={"text": "synthetic"})
        return "completed without permission"
    status = "in_progress" if mode == "native-subagent-progress" else "pending"
    request_call = {**call, "status": status, "sessionUpdate": "tool_call"}
    if name == "run_command":
        del request_call["rawInput"]  # args alone must still match the observation.
    expected = {"outcome": "selected", "optionId": allow}
    if mode == "native-reject":
        expected = {"outcome": "selected", "optionId": "deny"}
    elif mode == "native-cancel" or (mode.startswith("native-budget") and index > 0):
        expected = {"outcome": "cancelled"}
    decision = permission(request_call, expected)
    if mode == "native-replay":
        permission(request_call, {"outcome": "cancelled"})
        if prompt_seq > 1:
            permission({**request_call, "toolCallId": f"native-1-{index}"}, {"outcome": "cancelled"})

    if not subagent:
        update("in_progress")
    approved = decision.get("optionId") == allow
    if approved:
        record("native_execution", name=name)
    result = {"text": name + (" succeeded" if approved else " denied")}
    update("completed" if approved else "failed", rawOutput=result,
           content=[{"type": "content", "content": {"type": "text", **result}}])
    return result["text"]


def advertise_commands(session_id, *names):
    send({"method": "session/update", "params": {
        "sessionId": session_id,
        "update": {
            "sessionUpdate": "available_commands_update",
            "availableCommands": [{"name": name} for name in names],
        },
    }})


for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if "id" not in request:
        if method == "session/cancel":
            record("cancel")
        continue
    result = {}
    if method == "initialize":
        record("init", argv=sys.argv[1:])
        if scenario in {"startup-exit", "startup-zero", "wrapper-exit", "network-exit"}:
            message = {
                "startup-exit": "Deployment script stopped FAKE-PRIVATE /private/test",
                "startup-zero": "Deployment script stopped FAKE-PRIVATE",
                "wrapper-exit": "Refusing auth bridge outside AGY plugin session directory FAKE-PRIVATE",
                "network-exit": "DNS resolution failed FAKE-PRIVATE",
            }[scenario]
            for char in message:
                sys.stderr.write(char)
                sys.stderr.flush()
            raise SystemExit(0 if scenario == "startup-zero" else 23)
        if scenario in {"wrapper-warning", "auth-with-wrapper-warning"}:
            print(
                "Refusing auth bridge outside AGY plugin session directory FAKE-PRIVATE",
                file=sys.stderr,
                flush=True,
            )
        if scenario == "hang":
            time.sleep(60)
        result = {
            "protocolVersion": 1,
            "agentCapabilities": {
                "promptCapabilities": {
                    "image": scenario != "no-image",
                    "private": "must-not-publish",
                }
            },
        }
        if resume_mode and resume_mode != "unsupported":
            key = "session_capabilities" if resume_mode == "snake" else "sessionCapabilities"
            result["agentCapabilities"][key] = {"resume": {}, "close": {}}
    elif method == "session/resume":
        params = request["params"]
        record("resume", servers=len(params["mcpServers"]), cwd_ok=os.path.samefile(params["cwd"], "."))
        if resume_mode in {"error", "auth_error", "policy_error"}:
            code, message = {
                "error": (-32603, "Session unavailable"),
                "auth_error": (-32000, "Authentication required"),
                "policy_error": (-32000, "Account suspended"),
            }[resume_mode]
            send({"id": request["id"], "error": {"code": code, "message": message}})
            continue
        model, effort = "gemini-test", "low"
        tier = "changed" if resume_mode == "tier_change" else "initial"
        result = {"sessionId": params["sessionId"], **config(),
                  "_meta": {"antigravity": {"tier": {"id": tier}}}}
        advertise_commands(params["sessionId"], "review")
    elif method == "session/close":
        record("close")
    elif method == "session/new":
        record("new")
        if scenario == "post-init-exit":
            raise SystemExit(23)
        if scenario in {"auth", "auth-with-wrapper-warning", "refresh-tls", "refresh-denied", "policy-on-open"}:
            message = {
                "policy-on-open": "Account suspended",
                "refresh-tls": "Could not refresh credential: [SSL: UNEXPECTED_EOF_WHILE_READING]",
                "refresh-denied": 'Could not refresh credential: OAuth response {"error":"invalid_grant"}',
            }.get(scenario, "Authentication required")
            send(
                {
                    "id": request["id"],
                    "error": {
                        "code": -32000,
                        "message": message + " FAKE-PRIVATE /private/test",
                    },
                }
            )
            continue
        result = {"sessionId": "fake-session", **config()}
        if resume_mode:
            result["_meta"] = {"antigravity": {"tier": {"id": "initial"}}}
        if scenario == "variant-catalog":
            result["models"] = {
                "currentModelId": f"{model}-{effort}",
                "availableModels": [
                    {"modelId": f"{variant_models[1]}-{level}"} for level in variant_efforts
                ],
            }
        if scenario == "no-models":
            result = {"sessionId": "fake-session"}
        if scenario == "slash-commands":
            advertise_commands("fake-session", " /Review.Topic ")
            advertise_commands("other-session", "other-command")
    elif method == "session/set_config_option":
        option, value = request["params"]["configId"], request["params"]["value"]
        if scenario == "variant-catalog" or resume_mode:
            record("config", option=option, value=value)
        if option == "model":
            if scenario != "variant-catalog" or value in variant_models:
                model = value
        else:
            effort = value
        if scenario == "slash-commands":
            advertise_commands("fake-session", "/custom:refresh")
            advertise_commands("other-session", "other-command")
        result = config()
    elif method == "session/prompt":
        prompt_seq += 1
        blocks = request.get("params", {}).get("prompt", [])
        texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        if resume_mode:
            record("prompt", seq=prompt_seq, replay=any("<astrbot_history>" in t for t in texts))
        else:
            record("prompt", seq=prompt_seq, texts=texts,
                   block_types=[b.get("type") for b in blocks if isinstance(b, dict)])
        cur = active_scenario()
        native_results = []
        if cur.startswith("native-budget"):
            native_tool("run_command", 0, cur)
            if cur == "native-budget-search":
                for part in ("第一条命令", "已完成。"):
                    send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": part}}}})
                send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                    "toolCallId": "over", "name": "search_web", "sessionUpdate": "tool_call",
                    "status": "in_progress", "rawInput": {"query": "synthetic"}}}})
                continue  # Wait for session/cancel.
            native_tool("run_command", 1, cur)
            if cur == "native-budget-third":
                native_tool("write_file", 2, cur)
            if cur != "native-budget-empty":
                send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "第一条命令已完成。后续操作未获授权。"}}}})
            send({"id": request["id"], "result": {"stopReason": "end_turn"}})
            continue
        future_native = cur in {"future-native-approve", "future-native-reject", "future-native-failure"}
        if future_native:
            cur = cur.removeprefix("future-")
        if cur.startswith("native-subagent-") or cur in {
            "admin-native", "native-preview", "native-chain", "native-failure", "native-replay",
            "native-approve", "native-reject", "native-cancel",
        }:
            names = {"admin-native": ["invoke_subagent"], "native-approve": ["run_command", "write_file"],
                     "native-reject": ["run_command"], "native-cancel": ["run_command"]}.get(
                         cur, ["invoke_subagent", "run_command"])
            if cur.startswith("native-subagent-"):
                names = ["invoke_subagent"]
            if future_native:
                names = ["future_exec_tool"]
            native_results = [native_tool(name, index, cur) for index, name in enumerate(names)]
            if cur == "native-failure":
                send({"id": request["id"], "error": {"code": -32603, "message": "synthetic failure"}})
                continue
        if cur in {"builtin-search", "builtin-search-over-budget"}:
            for index in range(2 if cur == "builtin-search-over-budget" else 1):
                call = {"toolCallId": f"search-{prompt_seq}-{index}", "name": "search_web", "kind": "search"}
                args = {"query": "synthetic query"}
                send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                    **call, "sessionUpdate": "tool_call", "status": "in_progress", "rawInput": args, "args": args}}})
                send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                    **call, "sessionUpdate": "tool_call_update", "status": "completed"}}})
            if cur == "builtin-search-over-budget":
                continue  # Await cancellation after the second notification.
        if cur in {"builtin-denied", "partial-builtin-denied"}:
            if cur == "partial-builtin-denied":
                send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                    "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "prefix"}}}})
                time.sleep(0.05)
            send({"method": "session/update", "params": {"sessionId": "fake-session", "update": {
                "sessionUpdate": "tool_call", "toolCallId": "search-1", "name": "search_web",
                "status": "in_progress"}}})
            continue
        if cur in {
            "content-429", "content-429-quota", "content-429-retry-info",
            "content-429-after-text", "content-429-multiline",
        }:
            def text_update(text):
                send({"method": "session/update", "params": {
                    "sessionId": "fake-session", "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": text},
                    }}})

            if cur == "content-429-after-text":
                text_update("partial answer\n")
                time.sleep(0.05)
            diagnostic = "RESOURCE_EXHAUSTED: Resource has been exhausted (e.g. check quota)."
            if cur == "content-429-quota":
                diagnostic = "RESOURCE_EXHAUSTED: Daily quota exceeded"
            elif cur == "content-429-retry-info":
                diagnostic += ' RetryInfo {"retryDelay":"30s"}'
            elif cur == "content-429-multiline":
                diagnostic = (
                    "request failed: Post\n"
                    '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
                    "RESOURCE_EXHAUSTED (code 429): Resource has been exhausted (e.g. check quota)."
                )
            text_update(f"⚠ API error (attempt 1): {diagnostic}\n")
            # Attempt 2 arrives character by character: existing strong-rate
            # fast-fail may fire before this notice's trailing detail arrives.
            for char in f"⚠ API error (attempt 2): {diagnostic}\n":
                text_update(char)
            # No terminal response: failures must abort rather than succeed on
            # a fixture-generated RPC error.
            continue
        if cur in {"context-drop", "context-grow", "strong-quota", "strong-auth", "strong-rate", "partial-fatal"}:
            def update(value):
                send({"method": "session/update", "params": {
                    "sessionId": "fake-session", "update": value}})

            if cur.startswith("context-"):
                for used in (100000, 20000 if cur == "context-drop" else 110000):
                    update({"sessionUpdate": "usage_update", "used": used, "size": 200000})
                update({"sessionUpdate": "agent_message_chunk", "content": {
                    "type": "text", "text": "complete answer"}})
                send({"id": request["id"], "result": {"stopReason": "end_turn"}})
            else:
                update({"sessionUpdate": "usage_update", "usage": {"inputTokens": 150, "outputTokens": 1}})
                if cur == "partial-fatal":
                    update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "partial answer\n"}})
                    time.sleep(0.05)
                error = {"strong-quota": "Daily quota exhausted", "strong-auth": "401 UNAUTHENTICATED",
                         "partial-fatal": "Daily quota exhausted", "strong-rate": "429 RESOURCE_EXHAUSTED"}[cur]
                for attempt in range(1, 3 if cur == "strong-rate" else 2):
                    for char in f"⚠ API error (attempt {attempt}): {error}\n":
                        update({"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": char}})
                # Deliberately withhold prompt response. The next input must be
                # session/cancel, proving cancellation works after reader failure.
            continue
        if cur == "probe":
            send(
                {
                    "id": request["id"],
                    "error": {
                        "code": -32000,
                        "message": "Probe sent a forbidden prompt",
                    },
                }
            )
            continue
        if cur == "error-with-usage":
            send(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": "fake-session",
                        "update": {
                            "sessionUpdate": "usage_update",
                            "usage": {
                                "inputTokens": 650,
                                "cachedReadTokens": 100,
                                "outputTokens": 5,
                            },
                        },
                    },
                }
            )
            send(
                {
                    "id": request["id"],
                    "error": {
                        "code": -32000,
                        "message": "Upstream service unavailable",
                        "data": {
                            "usage": {
                                "inputTokens": 650,
                                "cachedReadTokens": 100,
                                "outputTokens": 5,
                            }
                        },
                    },
                }
            )
            continue
        if scenario in {
            "terminal-policy",
            "terminal-policy-failed",
            "terminal-verification",
            "terminal-region",
            "terminal-region-after-text",
            "retry-quota-only",
            "retry-eof-only",
            "retry-then-answer",
            "retry-multiline-eof-only",
            "retry-post-eof-only",
            "retry-stream-interrupted-only",
            "retry-multiline-then-answer",
            "retry-eof-terminal",
        }:
            region = "⚠ FAILED_PRECONDITION (code 400): User location is not supported for the API use."
            chunks = {
                "terminal-policy-failed": ("⚠ Account disabled",),
                "terminal-policy": ("\r\n⚠", "\ufe0f Your account has been ", "disabled."),
                "terminal-verification": ("⚠ Verifi", "cation Required"),
                "terminal-region": ("\n" + region,),
                "terminal-region-after-text": ("partial answer\n", region),
                "retry-quota-only": (
                    "⚠ API error (attempt 1): UNAVAILABLE ",
                    "(code 503): No capacity available for model gemini-2.5-pro on the server\n",
                    "⚠️ API error (attempt 2): UNAVAILABLE (code 503): No capacity available for model gemini-2.5-pro on the server",
                ),
                "retry-eof-only": (
                    "⚠ API error (attempt 1):",
                    " stream error: unexpected EOF\n",
                ),
                "retry-then-answer": (
                    "⚠️ API error (attempt 1): unexpected EOF\n",
                    "真实回复内容",
                ),
                "retry-multiline-eof-only": (
                    "⚠ API error (attempt 1): request failed: Post\n",
                    '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": unexpected EOF\n',
                ),
                "retry-post-eof-only": (
                    '\n⚠ API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF\n',
                ),
                "retry-stream-interrupted-only": (
                    "\n⚠ The stream was interrupted. Please continue the task you were working on.\n",
                ),
                "retry-multiline-then-answer": (
                    "⚠ API error (attempt 1): request failed: Post\n",
                    '"https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": unexpected EOF\n',
                    "真实回复内容",
                ),
                "retry-eof-terminal": (
                    '\n⚠ API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF\n',
                    "⚠ Agent execution terminated due to error.\n",
                ),
            }[scenario]
            for text in chunks:
                send(
                    {
                        "method": "session/update",
                        "params": {
                            "sessionId": "fake-session",
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": text},
                            },
                        },
                    }
                )
            stop = "failed" if scenario == "terminal-policy-failed" else "end_turn"
            send({"id": request["id"], "result": {"stopReason": stop}})
            continue
        if cur == "quota-error":
            send(
                {
                    "id": request["id"],
                    "error": {
                        "code": -32000,
                        "message": "Resource has been exhausted (quota). Retry after 12s.",
                        "data": {
                            "retryAfter": 12,
                            "usage": {"inputTokens": 200, "outputTokens": 0},
                        },
                    },
                }
            )
            continue
        if cur == "empty":
            send(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": "fake-session",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "   \n  "},
                        },
                    },
                }
            )
            result = {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 500, "outputTokens": 0},
            }
        elif cur == "usage":
            send(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": "fake-session",
                        "update": {
                            "sessionUpdate": "usage_update",
                            "usage": {
                                "inputTokens": 1000,
                                "cachedReadTokens": 400,
                                "outputTokens": 20,
                            },
                        },
                    },
                }
            )
            for kind, text in (
                ("agent_thought_chunk", "fake reasoning"),
                ("agent_message_chunk", "fake answer"),
            ):
                send(
                    {
                        "method": "session/update",
                        "params": {
                            "sessionId": "fake-session",
                            "update": {
                                "sessionUpdate": kind,
                                "content": {"type": "text", "text": text},
                            },
                        },
                    }
                )
            result = {
                "stopReason": "end_turn",
                "usage": {
                    "inputTokens": 1200,
                    "cachedReadTokens": 800,
                    "outputTokens": 42,
                },
            }
        elif cur == "no-cache-usage":
            send(
                {
                    "method": "session/update",
                    "params": {
                        "sessionId": "fake-session",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "fake answer"},
                        },
                    },
                }
            )
            result = {
                "stopReason": "end_turn",
                "usage": {"inputTokens": 300, "outputTokens": 15},
            }
        else:
            echo = cur in {"echo", "no-image", "slash-commands", "slash-commands-late", "variant-catalog"}
            answer = f"reply:{prompt_seq}" if echo else "fake answer"
            if cur.startswith("native-subagent-") or cur in {"native-approve", "native-reject", "native-cancel"}:
                answer = ", ".join(native_results)
            for kind, text in (
                ("agent_thought_chunk", "fake reasoning"),
                ("agent_message_chunk", answer),
            ):
                send(
                    {
                        "method": "session/update",
                        "params": {
                            "sessionId": "fake-session",
                            "update": {
                                "sessionUpdate": kind,
                                "content": {"type": "text", "text": text},
                            },
                        },
                    }
                )
            result = {"stopReason": "end_turn"}
    else:
        send(
            {
                "id": request["id"],
                "error": {"code": -32601, "message": "method not found"},
            }
        )
        continue
    send({"id": request["id"], "result": result})
    if method == "session/new" and scenario == "slash-commands-late":
        time.sleep(0.05)
        advertise_commands("fake-session", " /Review.Topic ")
