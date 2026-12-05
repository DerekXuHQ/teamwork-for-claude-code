#!/usr/bin/env python3
"""Build the sanitized Claude desktop-app (Code tab) succession fixture from a real session.

Usage (maintainer only; the output is committed):
  make.py <desktop record local_<uuid>.json> <cli transcript <cli-uuid>.jsonl> <first row index> <last row index>

What is kept: every row's type, key set, nesting, block types, tool names, tool input key names, tool_use ids
pairing, the desktop record's id fields (cliSessionId, lastAssistantCliSessionId, bridgeSessionIds, sessionId).
What is replaced: every id with a fixed fixture id, every free text with a placeholder; the quiz prompt and the
answer message get fixed synthetic text (QUESTION / ANSWER below), so no real conversation is copied.
"""
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DESKTOP_ID = "local_00000000-0000-4000-8000-0000000000d1"
LEAD_ID = "local_00000000-0000-4000-8000-0000000000a1"
CLI_ID = "00000000-0000-4000-8000-0000000000c1"
BRIDGE_ID = "session_fixturedesktopbridge"
QUESTION = "In your own words: what is this seat for, and when is it done?"
ANSWER = "[tw:FX] ANSWER lead(candidate) -> lead HO1\n1. ship the fixture app\n2. never force push\n3. waiting on the grade"
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
KEEP = {"type", "role", "name", "subtype", "recipient_kind", "stop_reason", "operation"}


def scrub(value, key=None, ids=None):
    if isinstance(value, dict):
        return {k: scrub(v, k, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, key, ids) for v in value]
    if not isinstance(value, str):
        return value
    if key in KEEP and re.fullmatch(r"[A-Za-z0-9_.:-]+", value):
        return value
    if key in ("sessionId", "session_id"):
        return CLI_ID
    if key in ("to", "recipient", "from"):
        return LEAD_ID
    if key in ("id", "tool_use_id", "uuid", "parentUuid", "messageId", "requestId", "promptId"):
        return ids.setdefault(value, f"fx-{len(ids):04d}")
    if key == "timestamp":
        return value
    return "x" * min(len(value), 12) if value else value


def main(record_path, transcript_path, first, last):
    record = json.loads(Path(record_path).read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in Path(transcript_path).read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = {}
    out = []
    for row in rows[int(first):int(last) + 1]:
        clean = scrub(row, None, ids)
        msg = clean.get("message") if isinstance(clean.get("message"), dict) else None
        if msg is not None and clean.get("type") == "user" and isinstance(msg.get("content"), str):
            msg["content"] = ("Another Claude session sent a message:\n<cross-session-message from=\"" + LEAD_ID +
                              "\">\n[tw:FX] QUIZ lead -> lead(candidate) HO1\n1. " + QUESTION + "\n</cross-session-message>")
        if msg is not None:
            for block in msg.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "SendMessage":
                    for k in ("message", "content"):
                        if k in block["input"]:
                            block["input"][k] = ANSWER if k == "message" else ANSWER[:40] + "…"
        out.append(clean)
    (HERE / "candidate.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out), encoding="utf-8")
    desk = {k: record[k] for k in ("recordKind", "sessionId", "cliSessionId", "lastAssistantCliSessionId", "bridgeSessionIds") if k in record}
    desk.update(sessionId=DESKTOP_ID, cliSessionId=CLI_ID, lastAssistantCliSessionId=CLI_ID, bridgeSessionIds=[BRIDGE_ID])
    desk["title"] = "fixture candidate"
    (HERE / "desktop-record.json").write_text(json.dumps(desk, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:5])
