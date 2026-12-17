"""Exercise the standalone hook against an offline loopback relay."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from hermes_cli.kanban_coverage import _digest


HOOK = Path(__file__).resolve().parents[2] / "scripts" / "stranded_alert_discord.py"


@pytest.fixture
def relay():
    class Relay(HTTPServer):
        status = read_status = 200
        reply_body = {"messageId": "123"}
        recent = "123"

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, body):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append((self.path, data))
            self.reply(server.status, server.reply_body)

        def do_GET(self):
            reads.append(self.path)
            self.reply(server.read_status, [{"id": server.recent}])

    posts, reads = [], []
    with Relay(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield server, posts, reads
        finally:
            server.shutdown()
            thread.join()


def run_hook(tmp_path, server, stdin, channels=None):
    args = [sys.executable, "-I", str(HOOK), "--relay", f"http://127.0.0.1:{server.server_port}"]
    if channels is None:
        path = tmp_path / ".config/atlas-kanban/alert-channels.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        channels = {"@stranded": "42", "stranded": "42", "default": "99"}
    else:
        path = tmp_path / "channels.json"
        args.extend(["--channels", str(path)])
    path.write_text(json.dumps(channels))
    return subprocess.run(args, cwd=tmp_path, input=stdin, text=True, capture_output=True,
                          env={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}, timeout=10)


def test_one_channel_and_readback_for_real_digest(tmp_path, relay):
    server, posts, reads = relay
    digest = _digest([{"board": board, "task_id": f"t_{board}"} for board in ("default", "other")])
    result = run_hook(tmp_path, server, json.dumps(digest))
    assert result.returncode == 0, result.stderr
    assert posts == [("/discord/channels/42/messages", {"content": digest["message"],
                                                       "sourceSession": "kanban-stranded-alert"})]
    assert reads == ["/discord/channels/42/messages?around=123&limit=1"]


def test_board_named_stranded_cannot_receive_the_all_board_digest(tmp_path, relay):
    server, posts, _ = relay
    digest = json.dumps(_digest([{"board": "other", "task_id": "t_a"}]))
    channels = {"stranded": "7"}
    refused = run_hook(tmp_path, server, digest, channels)
    channels["@stranded"] = "42"
    sent = run_hook(tmp_path, server, digest, channels)
    assert refused.returncode == 2 and sent.returncode == 0
    assert [path for path, _ in posts] == ["/discord/channels/42/messages"]


def test_oversize_digest_counts_omitted_cards_not_sample_size(tmp_path, relay):
    server, posts, _ = relay
    first = "Kanban: no running dispatcher\nfirst (2): t_a, t_b"
    digest = {"message": first + "\nsecond (120): " + "x" * 2000, "total": 122,
              "alerts": [{"task_id": "t_a"}, {"task_id": "t_b"}]}
    result = run_hook(tmp_path, server, json.dumps(digest), {"@stranded": "7"})
    assert result.returncode == 0, result.stderr
    (path, body), = posts
    assert path == "/discord/channels/7/messages"
    assert len(body["content"]) <= 2000 and body["content"] == first + "\n+120 more"


def test_bad_stdin_or_missing_destination_never_posts(tmp_path, relay):
    server, posts, _ = relay
    for stdin in ("not json", "{}", '{"message":" ","total":1,"alerts":[]}'):
        result = run_hook(tmp_path, server, stdin)
        assert result.returncode == 2 and "stdin" in result.stderr
    digest = _digest([{"board": "default", "task_id": "t_a"}])
    result = run_hook(tmp_path, server, json.dumps(digest), {"default": "99"})
    assert result.returncode == 2 and "channel" in result.stderr
    assert not posts


@pytest.mark.parametrize("status, error", [(422, "HTTP 422"), (200, "messageId")])
def test_no_success_receipt_on_relay_failure(tmp_path, relay, status, error):
    server, posts, reads = relay
    server.status, server.reply_body = status, {"error": "robotic-dump"}
    digest = _digest([{"board": "default", "task_id": "t_a"}])
    result = run_hook(tmp_path, server, json.dumps(digest))
    assert result.returncode == 1 and error in result.stderr
    assert len(posts) == 1 and not reads


@pytest.mark.parametrize("read_status", [200, 503])
def test_readback_failure_warns_but_acknowledges_post(tmp_path, relay, read_status):
    server, posts, reads = relay
    server.read_status, server.recent = read_status, "999"
    result = run_hook(tmp_path, server, json.dumps(_digest([{"board": "default", "task_id": "t_a"}])))
    assert result.returncode == 0, result.stderr
    assert "warning" in result.stderr.lower() and "123" in result.stderr
    assert len(posts) == len(reads) == 1


def test_rate_limit_wait_and_readback_fit_within_hook_deadline(monkeypatch, relay):
    from hermes_cli import kanban_coverage as coverage
    from scripts import stranded_alert_discord as hook
    server, _, _ = relay
    url = urlsplit(f"http://127.0.0.1:{server.server_port}")
    with patch.object(hook, "HTTPConnection", wraps=hook.HTTPConnection) as connect:
        hook.request(url, "/messages", {"content": "test"})
        hook.request(url, "/messages?around=123&limit=1")
    post, read = (call.kwargs["timeout"] for call in connect.call_args_list)
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch._kanban_config_readonly",
                        lambda: {"stranded_alert": {"command": ["hook"]}})
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
        coverage._deliver([{"board": "other", "task_id": "t_a"}])
    # Allow the relay to wait out a 429 reset and still finish its REST call.
    assert post > 60 and 0 < read < post
    assert post + read < run.call_args.kwargs["timeout"]
