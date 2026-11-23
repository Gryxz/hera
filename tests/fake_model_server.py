"""A fake OpenAI-compatible model server for the model host tests. Standard library only, invented
replies only. Run as:

    python -I fake_model_server.py --port N --mode MODE --record FILE [--context N] [--delay S]
                                   [--ignore-term] [--bind-address ADDR]

Flags it does not know (--model, --host, --ctx-size, ... of a runtime port) are accepted and recorded
in the startup line ("argv").

Serves GET /v1/models and POST /v1/chat/completions on 127.0.0.1. Modes:

    normal           answers everything
    slow_start       sleeps --delay seconds (default 30) before listening
    fail_start       exits with status 1 at once
    crash_after:N    answers N completions, then exits (status 3) right after the Nth reply
    hang_after:N     answers N completions, then never answers anything again (stays alive)
    spawn_child      starts a grandchild (same process group) that sleeps, to show that the
                     whole group is killed

Conformance behaviour (`hera host check`, see tests/test_hostcheck.py): every mode answers a request
that carries `tools` with a tool call (unless the mode says otherwise), answers a request whose last
message is a tool result with text, honours max_tokens ("count" prompts produce a long numbered
reply cut at max_tokens, finish_reason "length"), and stays silent about reasoning unless the mode
says otherwise:

    think_field      always adds message.reasoning_content (thinking is on whatever is asked)
    think_inline     always puts <think>...</think> in the content
    think_unless_off adds reasoning_content unless chat_template_kwargs.enable_thinking is false
    no_tools         never calls a tool, only answers in text
    bad_tool_args    calls the tool with arguments that are not JSON
    ignore_max       ignores max_tokens
    empty_models     lists no models
    no_models_route  answers 404 for GET /v1/models (readiness /health still 200)

--record FILE gets JSON lines: one at startup with the sorted NAMES of the environment variables
(never values), the pid and the --context value, one for a grandchild, and one per request with the
path and the parsed body.
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_lock = threading.Lock()
_state = {"completions": 0, "hung": False}


def record(path, obj):
    line = (json.dumps(obj, sort_keys=True) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def completion(body, mode, raw_len):
    """The reply to one chat completion (see the module docstring for the modes)."""
    msgs = body.get("messages") or []
    last = msgs[-1] if msgs else {}
    text = str(last.get("content") or "")
    kwargs = body.get("chat_template_kwargs") or {}
    msg = {"role": "assistant", "content": "fake reply"}
    finish, done = "stop", 2
    tools = body.get("tools") or []
    if tools and last.get("role") != "tool" and mode != "no_tools":
        name = tools[0]["function"]["name"]
        args = "not json {" if mode == "bad_tool_args" else json.dumps({"a": 2, "b": 3})
        msg = {"role": "assistant", "content": None,
               "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": name, "arguments": args}}]}
        finish = "tool_calls"
    elif last.get("role") == "tool":
        msg["content"] = "the result is 5"
    elif "count" in text.lower():
        want = 200 if mode == "ignore_max" else min(200, int(body.get("max_tokens") or 200))
        msg["content"] = " ".join(str(i) for i in range(1, want + 1))
        done = want
        finish = "length" if want < 200 or mode != "ignore_max" else "stop"
    if mode == "think_field" or (mode == "think_unless_off" and kwargs.get("enable_thinking") is not False):
        msg["reasoning_content"] = "let me think"
    if mode == "think_inline" and isinstance(msg["content"], str):
        msg["content"] = "<think>hmm</think>" + msg["content"]
    return {"id": "fake-1", "object": "chat.completion", "model": "fake-9b",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": max(1, raw_len // 4), "completion_tokens": done,
                      "total_tokens": max(1, raw_len // 4) + done}}


def make_handler(args, mode, limit):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, status, obj):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()

        def _maybe_hang(self):
            if _state["hung"]:
                time.sleep(3600)

        def do_GET(self):
            self._maybe_hang()
            if self.path == "/v1/models":
                if mode == "no_models_route":
                    self._reply(404, {"error": {"message": "not found"}})
                    return
                data = [] if mode == "empty_models" else [{"id": "fake-9b", "object": "model"}]
                self._reply(200, {"object": "list", "data": data})
            elif self.path == "/health":
                self._reply(200, {"status": "ok"})
            else:
                self._reply(404, {"error": {"message": "not found"}})

        def do_POST(self):
            self._maybe_hang()
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"unparsed": True}
            record(args.record, {"path": self.path, "body": body})
            if self.path != "/v1/chat/completions":
                self._reply(404, {"error": {"message": "not found"}})
                return
            self._reply(200, completion(body, mode, len(raw)))
            with _lock:
                _state["completions"] += 1
                n = _state["completions"]
            if mode == "crash_after" and n >= limit:
                os._exit(3)
            if mode == "hang_after" and n >= limit:
                _state["hung"] = True
    return Handler


class _Server(ThreadingHTTPServer):
    """http.server's server_bind calls socket.getfqdn(host) between bind() and listen(); on the
    GitHub macOS runners a reverse lookup of 127.0.0.1 takes about 35 s (measured), so the port is
    bound but refuses connections for that long. The fake server does not need a server name."""
    def server_bind(self):
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int)                     # absent: taken from OLLAMA_HOST like Ollama
    ap.add_argument("--mode", default="normal")
    ap.add_argument("--record", required=True)
    ap.add_argument("--context", default="")
    ap.add_argument("--delay", type=float, default=30.0)
    ap.add_argument("--ignore-term", action="store_true")
    ap.add_argument("--bind-address", default="127.0.0.1")          # "0.0.0.0" proves the listener check
    args, _unknown = ap.parse_known_args()                  # runtime-port flags (--model, --host, ...) are recorded
    if args.port is None:
        args.port = int(os.environ["OLLAMA_HOST"].rpartition(":")[2])
    mode, _, num = args.mode.partition(":")
    if mode not in ("normal", "slow_start", "fail_start", "crash_after", "hang_after", "spawn_child",
                    "think_field", "think_inline", "think_unless_off", "no_tools", "bad_tool_args",
                    "ignore_max", "empty_models", "no_models_route"):
        print("unknown mode", file=sys.stderr)
        return 2
    limit = int(num) if num else 0
    if args.ignore_term:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    record(args.record, {"env": sorted(os.environ), "pid": os.getpid(), "mode": args.mode,
                         "context": args.context, "argv": sys.argv[1:],
                         "env_values": {k: v for k, v in os.environ.items() if k.startswith(("OLLAMA_", "HERA_"))}})
    if mode == "fail_start":
        print("fake model server: failing on purpose", file=sys.stderr)
        return 1
    if mode == "slow_start":
        time.sleep(args.delay)
    if mode == "spawn_child":
        child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"])
        record(args.record, {"grandchild": child.pid, "pid": os.getpid()})
    srv = _Server((args.bind_address, args.port), make_handler(args, mode, limit))
    srv.daemon_threads = True
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
