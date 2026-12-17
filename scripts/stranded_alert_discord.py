#!/usr/bin/env python3
"""Post one Kanban stranded digest through the loopback Discord relay.

Use the capped-alert channel map's '@stranded' entry, never an individual
board's channel. Exit 0 on a messageId (read-back is advisory), 1 on delivery
failure, 2 on invalid stdin or configuration. Standard library only.
"""
import argparse
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit


LIMIT = 2000


def content(digest):
    if not isinstance(digest, dict):
        raise ValueError("expected a JSON object")
    message, total = digest.get("message"), digest.get("total")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("expected a non-empty message")
    if type(total) is not int or total < 1 or not isinstance(digest.get("alerts"), list):
        raise ValueError("expected a positive total and an alerts list")
    if len(message) <= LIMIT:
        return message

    # Preserve whole board summaries. A line may represent many more cards
    # than the five IDs shown, and alerts itself is only a sample.
    header, *boards = message.splitlines()
    tail = f"\n+{total} more"
    text = header[:LIMIT - len(tail)]
    remaining = total
    for line in boards:
        match = re.match(r"[\w-]+ \((\d+)\):", line)
        count = int(match[1]) if match else 1
        suffix = f"\n+{remaining - count} more"
        if count >= remaining or len(text) + 1 + len(line) + len(suffix) > LIMIT:
            break
        text += "\n" + line
        remaining -= count
        tail = suffix
    return text + tail


def request(relay, path, body=None):
    # Allow for a queued 429 reset plus the relay's 60s REST timeout.
    # Read-back is advisory and must fit inside the remaining hook budget.
    conn = HTTPConnection(relay.hostname, relay.port, timeout=120 if body is not None else 5)
    try:
        if body is None:
            conn.request("GET", path)
        else:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if not 200 <= response.status < 300:
            raise ValueError(f"HTTP {response.status}")
        return json.load(response)
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channels", type=Path, default=Path.home() / ".config/atlas-kanban/alert-channels.json")
    parser.add_argument("--relay", default="http://127.0.0.1:3100")
    args = parser.parse_args()
    try:
        text = content(json.load(sys.stdin))
    except ValueError as exc:
        parser.error(f"invalid stranded digest on stdin: {exc}")
    try:
        relay = urlsplit(args.relay)
        if relay.scheme != "http" or relay.hostname not in ("127.0.0.1", "::1", "localhost"):
            parser.error("relay must be loopback HTTP")
        channels = json.loads(args.channels.read_text(encoding="utf-8"))
        # '@' cannot occur in a board slug. Never fall back to a board's route.
        channel = str(channels.get("@stranded", "")).strip() if isinstance(channels, dict) else ""
        if not re.fullmatch(r"[0-9]+", channel):
            parser.error(f"missing or invalid '@stranded' channel in {args.channels}")
    except (OSError, ValueError) as exc:
        parser.error(f"invalid relay or channel map: {exc}")

    path = f"{relay.path.rstrip('/')}/discord/channels/{channel}/messages"
    try:
        posted = request(relay, path, {"content": text, "sourceSession": "kanban-stranded-alert"})
        if not isinstance(posted, dict) or not posted.get("messageId"):
            raise ValueError("relay did not return a messageId")
    except (HTTPException, OSError, ValueError) as exc:
        print(f"stranded-alert: could not post digest: {exc}", file=sys.stderr)
        return 1

    # Once the relay acknowledges the POST, a nonzero exit would repost the
    # same digest next scan. A failed verification is not a failed delivery.
    message_id = str(posted["messageId"])
    try:
        messages = request(relay, f"{path}?around={message_id}&limit=1")
        if not isinstance(messages, list) or not any(
            isinstance(m, dict) and str(m.get("id")) == message_id for m in messages
        ):
            raise ValueError("posted message not found")
    except (HTTPException, OSError, ValueError) as exc:
        print(f"stranded-alert: warning: posted message {message_id} but read-back failed: {exc}",
              file=sys.stderr)
    else:
        print(f"stranded-alert: posted and read back message {message_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
