# Linkrot Scout

A small tool-calling agent that audits the links in a README. The model
decides which links to check through a real `check_url` tool, then writes
the alive / redirected / broken report itself.

Built for the DEV Sentry Agent Tracing Challenge. Every run is traced with
Sentry Agent Tracing manual instrumentation (Python SDK 3.1.0):

```
invoke_agent Linkrot Scout        gen_ai.invoke_agent
├─ chat <model>                   gen_ai.chat          (tokens, latency)
├─ execute_tool check_url         gen_ai.execute_tool  (args, result)
│  └─ HEAD https://…              http.client          (auto)
└─ chat <model>                   gen_ai.chat
```

## Run it

```bash
pip install sentry-sdk
export OPENROUTER_API_KEY=...        # any OpenAI-compatible key works
export SENTRY_DSN=...                # optional; see below
python3 agent.py sample-readme.md --mode naive
python3 agent.py sample-readme.md --mode fixed
```

Without `SENTRY_DSN`, envelopes are captured to `traces.jsonl` by a file
transport so the exact span tree can be inspected offline. With a DSN the
same spans go to Sentry (Explore → Agents: Conversations / Traces / LLM Calls).

## The two modes

- `--mode naive` — the first version: re-checks duplicate URLs, downloads
  full page bodies, pastes 4 KB of each body back to the model.
- `--mode fixed` — dedupes URLs, uses HEAD (range-GET fallback), returns a
  compact `{url, status, final_url}` tool result.

Measured on `sample-readme.md` (7 links, 2 duplicates, 1 redirect, 1 dead):

| mode  | tool calls | input tokens | output tokens | wall time |
|-------|-----------:|-------------:|--------------:|----------:|
| naive | 7          | 9,555        | 1,000         | 18.8 s    |
| fixed | 5          | 1,313        | 643           | 12.6 s    |

The traces are what exposed the waste: duplicate `execute_tool` spans for
the same URL, and a second `gen_ai.chat` span carrying ~8k input tokens of
pasted HTML the model never needed.
