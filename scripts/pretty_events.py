#!/usr/bin/env python3
"""Turn `opencode run --format json` events (stdin) into a readable log (stdout).

Meant to sit after `tee events.jsonl` so the raw JSON is still written to disk untouched. It only formats: it never
fails on an event it does not understand (those are echoed, truncated) and it passes through lines that are not JSON.
Tool calls are wrapped in GitHub Actions ::group:: folds; set PRETTY_PLAIN=1 to drop them outside Actions.
"""

import json
import os
import sys

GROUPS = os.environ.get("GITHUB_ACTIONS") == "true" and not os.environ.get("PRETTY_PLAIN")
LIMIT = 4000  # characters of tool output shown inside a fold


def clip(text, n=200):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 1] + "…"


def summary_of(tool, tool_input):
    """The one argument worth showing in a tool call's title."""
    if not isinstance(tool_input, dict):
        return clip(tool_input)
    for key in ("command", "filePath", "file_path", "path", "pattern", "url", "query", "description"):
        if tool_input.get(key):
            return clip(tool_input[key])
    return clip(json.dumps(tool_input, sort_keys=True))


def tool_event(part):
    state = part.get("state") or {}
    status = state.get("status")
    if status not in ("completed", "error"):  # only report a call once it has finished
        return
    tool = part.get("tool", "tool")
    mark = "✘" if status == "error" else "✔"
    title = f"{mark} {tool}: {summary_of(tool, state.get('input'))}"
    started_ended = state.get("time") or {}
    if started_ended.get("start") and started_ended.get("end"):
        title += f"  ({(started_ended['end'] - started_ended['start']) / 1000:.1f}s)"
    output = state.get("output") if status == "completed" else state.get("error")
    output = str(output or "").rstrip()
    if len(output) > LIMIT:
        output = output[:LIMIT] + f"\n… ({len(output) - LIMIT} more characters)"
    if GROUPS:
        print(f"::group::{title}")
        print(output)
        print("::endgroup::")
    else:
        print(title)
        if status == "error" and output:
            print("    " + clip(output, 400))


def step_finish(part):
    tokens = part.get("tokens") or {}
    cache = tokens.get("cache") or {}
    bits = [
        f"in {tokens.get('input', 0)}",
        f"out {tokens.get('output', 0)}",
        f"cache {cache.get('read', 0)}r/{cache.get('write', 0)}w",
    ]
    if part.get("cost"):
        bits.append(f"${part['cost']:.4f}")
    print(f"· step done ({', '.join(bits)}) {part.get('reason', '')}".rstrip())


def handle(event):
    kind = event.get("type")
    part = event.get("part") or {}
    if kind == "text":
        text = (part.get("text") or "").strip()
        if text:
            print(f"💬 {text}")
    elif kind in ("tool_use", "tool"):
        tool_event(part)
    elif kind == "step_finish":
        step_finish(part)
    elif kind == "step_start":
        pass
    elif kind == "error":
        error = event.get("error") or {}
        print(f"::error::{clip(error.get('data', {}).get('message') or error.get('message') or error, 500)}")
    else:
        print(f"? {clip(json.dumps(event, sort_keys=True), 300)}")


def main():
    for line in sys.stdin:
        line = line.rstrip("\n")
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError
        except ValueError:
            print(line)
        else:
            try:
                handle(event)
            except Exception as error:  # a surprise in one event must never stop the log
                print(f"? unreadable event ({error!r}): {clip(line, 300)}")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
