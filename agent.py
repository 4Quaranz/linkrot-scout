#!/usr/bin/env python3
"""Linkrot Scout: a small tool-calling agent that audits README links.

The model decides which links to check via a real tool (`check_url`).
Every run is traced with Sentry Agent Tracing manual instrumentation:
  gen_ai.invoke_agent -> gen_ai.chat -> gen_ai.execute_tool

Two modes ship side by side so the traces can be compared:
  --mode naive : the first version. It re-checks duplicate URLs, downloads
                 full page bodies, and pastes them back to the model.
  --mode fixed : dedupes URLs, uses HEAD (GET fallback), and returns a
                 compact tool result to the model.

Env:
  SENTRY_DSN          optional; without it traces are captured locally
                      to traces.jsonl so the span tree can be inspected.
  OPENROUTER_API_KEY  model access (free model by default).
  MODEL               override model id.
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid

import sentry_sdk

MODEL = os.environ.get("MODEL", "nvidia/nemotron-3.5-super-vl:free")
AGENT_NAME = "Linkrot Scout"
LOCAL_TRACES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "traces.jsonl")


def init_sentry():
    dsn = os.environ.get("SENTRY_DSN")
    kwargs = dict(traces_sample_rate=1.0,
                  data_collection={"gen_ai": {"inputs": True, "outputs": True}})
    if dsn:
        sentry_sdk.init(dsn=dsn, **kwargs)
        return "sentry"
    # No DSN yet: capture envelopes locally instead of dropping them.

    from sentry_sdk.transport import Transport

    class FileTransport(Transport):
        def capture_envelope(self, envelope):
            for item in envelope.items:
                payload = item.get_bytes()
                with open(LOCAL_TRACES, "ab") as fh:
                    fh.write(payload + b"\n")

    sentry_sdk.init(dsn="https://public@example.invalid/1",
                    transport=FileTransport, **kwargs)
    return "local"


def extract_urls(markdown):
    return re.findall(r"https?://[^\s)\]\"'<>]+", markdown)


def check_url(url, mode):
    """Tool: check one URL. Naive downloads the body; fixed uses HEAD."""
    started = time.time()
    method = "GET" if mode == "naive" else "HEAD"
    req = urllib.request.Request(url, method=method,
                                 headers={"User-Agent": "linkrot-scout/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read(200_000) if mode == "naive" else b""
            result = {"url": url, "status": resp.status, "final_url": resp.geturl()}
            if mode == "naive":
                result["body_excerpt"] = body.decode("utf-8", "replace")[:4000]
            return result
    except urllib.error.HTTPError as e:
        if mode == "fixed" and e.code in (403, 405, 501):
            req = urllib.request.Request(url, method="GET",
                                         headers={"User-Agent": "linkrot-scout/1.0",
                                                  "Range": "bytes=0-0"})
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    return {"url": url, "status": resp.status, "final_url": resp.geturl()}
            except urllib.error.HTTPError as e2:
                return {"url": url, "status": e2.code, "error": str(e2.reason)}
            except Exception as e2:  # noqa: BLE001
                return {"url": url, "status": None, "error": type(e2).__name__}
        return {"url": url, "status": e.code, "error": str(e.reason)}
    except Exception as e:  # noqa: BLE001
        return {"url": url, "status": None, "error": type(e).__name__}
    finally:
        result_latency = time.time() - started
        check_url.last_latency = result_latency


TOOLS = [{
    "type": "function",
    "function": {
        "name": "check_url",
        "description": "Check whether one URL is alive. Returns HTTP status and final URL after redirects.",
        "parameters": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
}]


def call_model(messages):
    """One chat completion, wrapped in a gen_ai.chat span."""
    payload = {"model": MODEL, "messages": messages, "tools": TOOLS,
               "tool_choice": "auto", "max_tokens": 700}
    data = json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions", data=data,
        headers={"Content-Type": "application/json"})
    key = os.environ.get("OPENROUTER_API_KEY")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    else:
        # Local harness: registered connector surrogate (never a raw key here).
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import add_surrogate_to_request
        add_surrogate_to_request(req, "custom.openrouter",
                                 allowed_hosts=["openrouter.ai"])
    with sentry_sdk.start_span(name=f"chat {MODEL}", attributes={"sentry.op": "gen_ai.chat"}) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.request.model", MODEL)
        span.set_attribute("gen_ai.input.messages", json.dumps(messages)[:8000])
        with urllib.request.urlopen(req, timeout=120) as resp:
            body = json.loads(resp.read())
        usage = body.get("usage") or {}
        span.set_attribute("gen_ai.response.model", body.get("model", MODEL))
        span.set_attribute("gen_ai.usage.input_tokens", usage.get("prompt_tokens"))
        span.set_attribute("gen_ai.usage.output_tokens", usage.get("completion_tokens"))
        span.set_attribute("gen_ai.usage.total_tokens", usage.get("total_tokens"))
        message = body["choices"][0]["message"]
        span.set_attribute("gen_ai.output.messages", json.dumps([message])[:8000])
        return message, usage


def run(readme_path, mode):
    with open(readme_path) as fh:
        markdown = fh.read()
    urls = extract_urls(markdown)
    if mode == "fixed":
        seen, deduped = set(), []
        for u in urls:
            if u not in seen:
                seen.add(u)
                deduped.append(u)
        urls = deduped
    conversation_id = uuid.uuid4().hex
    try:
        sentry_sdk.ai.set_conversation_id(conversation_id)
    except Exception:  # noqa: BLE001 - older SDKs
        pass
    sentry_sdk.set_tag("scout.mode", mode)
    stats = {"mode": mode, "urls_found": len(urls), "tool_calls": 0,
             "input_tokens": 0, "output_tokens": 0, "model_calls": 0}
    messages = [
        {"role": "system", "content":
         "You are Linkrot Scout. Audit the links using check_url for EVERY url "
         "listed, one tool call per url, then write a short report: alive, "
         "redirected, broken. Do not guess statuses."},
        {"role": "user", "content": "Audit these README links:\n" + "\n".join(urls)},
    ]
    started = time.time()
    with sentry_sdk.start_span(name=f"invoke_agent {AGENT_NAME}",
                               attributes={"sentry.op": "gen_ai.invoke_agent"}) as agent_span:
        agent_span.set_attribute("gen_ai.agent.name", AGENT_NAME)
        agent_span.set_attribute("gen_ai.conversation.id", conversation_id)
        for _ in range(12):
            message, usage = call_model(messages)
            stats["model_calls"] += 1
            stats["input_tokens"] += usage.get("prompt_tokens") or 0
            stats["output_tokens"] += usage.get("completion_tokens") or 0
            tool_calls = message.get("tool_calls") or []
            messages.append(message)
            if not tool_calls:
                stats["report"] = message.get("content")
                break
            for call in tool_calls:
                args = json.loads(call["function"]["arguments"] or "{}")
                url = args.get("url", "")
                with sentry_sdk.start_span(name="execute_tool check_url",
                                           attributes={"sentry.op": "gen_ai.execute_tool"}) as tool_span:
                    tool_span.set_attribute("gen_ai.tool.name", "check_url")
                    tool_span.set_attribute("gen_ai.tool.call.arguments", json.dumps(args))
                    result = check_url(url, mode)
                    tool_span.set_attribute("gen_ai.tool.call.result",
                                       json.dumps(result)[:4000])
                    if result.get("status") and result["status"] >= 400:
                        tool_span.status = "internal_error"
                stats["tool_calls"] += 1
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps(result)})
    stats["wall_seconds"] = round(time.time() - started, 2)
    stats["conversation_id"] = conversation_id
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("readme")
    parser.add_argument("--mode", choices=["naive", "fixed"], default="fixed")
    args = parser.parse_args()
    where = init_sentry()
    stats = run(args.readme, args.mode)
    stats["traces_sent_to"] = where
    sentry_sdk.flush(timeout=10)
    print(json.dumps(stats, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
