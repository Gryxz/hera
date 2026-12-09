"""A stand-in for the `hera-gateway` child: protocol 1 with amendment A1, no network at all.

Speaks `hello`, `configure`, `resolve`, `open`, `close`, `exchange` and `shutdown` on stdin and
stdout like the Rust child (DR-RUST-2 sections 3.4, 3.5 and 12), and answers from a JSON script
named by the environment variable `FAKE_GATEWAY_SCRIPT`. A bad frame is answered by one `fatal`
frame and exit status 2, as in the Rust child. Every frame received is appended to the script's
`log` file as one JSON line (header, body, spawn number, whether an exchange used the held
connection), so tests can see exactly where secrets travel.

Script keys (all optional):

    proto, version, features   the `hello_ok` fields (default 1, "fake-1", [])
    log                        path of the JSON-lines log
    replies                    {"resolve" | "open" | "exchange": [reply, ...]}, used in order,
                               the last one repeating. A reply is either a failure,
                               {"failure": {"code": ..., "stage": ...}} (may_have_arrived follows
                               the hera-ipc rule unless given), or the success fields:
                               resolve {"addresses"}; open {"der_hex", "address"};
                               exchange {"status", "headers", "body" (text) or "body_size"}.
    crash                      [{"spawn": n, "on": type, "when": "before_reply" | "after_reply"}]:
                               exit with status 3 at the first frame of that type in spawn n
    silent                     [type, ...]: read those frames and never answer
    oversized                  [type, ...]: answer them with a header length over the limit
    raw_reply                  {type: header}: answer that type with this header, as given

Spawns are counted in `<script>.spawns`, so a crash can be limited to the first child.
"""
import json
import os
import struct
import sys
import time

MAX_HEADER_LEN = 65_536
MAX_BODY_LEN = 16_777_216
DEST_FIELDS = {"name", "kind", "scheme", "host", "port", "path_prefix", "secret_headers", "local",
               "timeout_ms", "max_response_bytes", "worker"}
TEST_FIELDS = {"test_resolve", "test_connect", "test_allow_loopback"}
FIELDS = {
    "hello": {"proto"}, "shutdown": set(), "resolve": {"id", "dest"}, "close": {"id"},
    "open": {"id", "dest", "address", "deadline_ms"},
    "exchange": {"id", "dest", "method", "target", "headers", "deadline_ms"},
}


class Fatal(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def may_have_arrived(code, stage):
    """hera-ipc `codes::may_have_arrived`, copied as amendment A1 item 5 requires."""
    if stage == "read" or code == "deadline":
        return True
    if stage in ("check", "resolve"):
        return False
    refused_or_tls = code in ("connect_refused", "tls_failed", "certificate_invalid", "pin_mismatch")
    return not (refused_or_tls or (code == "connection_closed" and stage == "handshake"))


class FakeChild:
    def __init__(self, script_path):
        with open(script_path, encoding="utf-8") as f:
            self.script = json.load(f)
        self.spawn = self._count_spawn(script_path + ".spawns")
        self.destinations = {}
        self.held = None                        # (id, dest) of the held connection
        self.used = {"resolve": 0, "open": 0, "exchange": 0}
        self.crashed_on = set()
        self.hello_done = False

    @staticmethod
    def _count_spawn(path):
        n = 1
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                n = int(f.read() or "0") + 1
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(n))
        return n

    # -- frames
    def read_frame(self, stdin):
        prefix = stdin.read(4)
        if not prefix:
            return None
        if len(prefix) != 4:
            raise Fatal("truncated_frame")
        header_len = struct.unpack(">I", prefix)[0]
        if not 1 <= header_len <= MAX_HEADER_LEN:
            raise Fatal("frame_length")
        header = stdin.read(header_len)
        body_prefix = stdin.read(4)
        if len(header) != header_len or len(body_prefix) != 4:
            raise Fatal("truncated_frame")
        body_len = struct.unpack(">I", body_prefix)[0]
        if body_len > MAX_BODY_LEN:
            raise Fatal("frame_length")
        body = stdin.read(body_len)
        if len(body) != body_len:
            raise Fatal("truncated_frame")
        try:
            text = header.decode("utf-8")
        except UnicodeDecodeError:
            raise Fatal("invalid_utf8") from None
        try:
            message = json.loads(text)
        except ValueError:
            raise Fatal("invalid_json") from None
        if not isinstance(message, dict) or message.get("type") not in FIELDS.keys() | {"configure"}:
            raise Fatal("unknown_type")
        return message, body

    def write(self, header, body=b""):
        data = json.dumps(header).encode("utf-8")
        if header["type"] in self.script.get("oversized", ()):
            data = b"x" * (MAX_HEADER_LEN + 1)
        out = sys.stdout.buffer
        out.write(struct.pack(">I", len(data)) + data + struct.pack(">I", len(body)) + body)
        out.flush()

    def log(self, message, body, **extra):
        path = self.script.get("log")
        if path:
            entry = {"spawn": self.spawn, "header": message, "body": body.decode("latin-1"), **extra}
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")

    # -- the loop
    def run(self):
        stdin = sys.stdin.buffer
        while True:
            try:
                frame = self.read_frame(stdin)
                if frame is None:
                    return 0
                message, body = frame
                kind = message["type"]
                self.log(message, body, held=kind == "exchange" and self._uses_held(message))
                self._maybe_crash(kind, "before_reply")
                if kind in self.script.get("silent", ()):
                    time.sleep(3600)
                if kind in self.script.get("raw_reply", {}):
                    self.write(self.script["raw_reply"][kind])
                elif kind == "shutdown":
                    self._check(message, body)
                    return 0
                else:
                    self.answer(kind, message, body)
                self._maybe_crash(kind, "after_reply")
            except Fatal as fatal:
                self.write({"type": "fatal", "code": fatal.code})
                return 2

    def _maybe_crash(self, kind, when):
        for rule in self.script.get("crash", ()):
            if (rule["spawn"] == self.spawn and rule["on"] == kind and rule["when"] == when
                    and kind not in self.crashed_on):
                self.crashed_on.add(kind)
                sys.stdout.flush()
                os._exit(3)

    def _check(self, message, body, allow_body=False):
        kind = message["type"]
        fields = set(message) - {"type"}
        if kind == "configure":
            allowed = {"destinations"} | (TEST_FIELDS if "test-seams" in self.features else set())
            ok = "destinations" in fields and fields <= allowed
        else:
            ok = fields == FIELDS[kind]
        if not ok or (body and not allow_body):
            raise Fatal("invalid_message")
        if kind != "hello" and not self.hello_done:
            raise Fatal("unexpected_message")

    @property
    def features(self):
        return self.script.get("features", [])

    def answer(self, kind, message, body):
        self._check(message, body, allow_body=kind == "exchange")
        getattr(self, "on_" + kind)(message, body)

    # -- messages
    def on_hello(self, message, body):
        self.hello_done = True
        self.write({"type": "hello_ok", "proto": self.script.get("proto", 1),
                    "version": self.script.get("version", "fake-1"), "features": self.features})

    def on_configure(self, message, body):
        names = []
        for d in message["destinations"]:
            if not isinstance(d, dict) or not set(d) <= DEST_FIELDS or not DEST_FIELDS - {"worker"} <= set(d):
                raise Fatal("invalid_message")
            if (d["kind"] == "worker") != ("worker" in d) or d["name"] in names:
                raise Fatal("invalid_message")
            names.append(d["name"])
        self.destinations = {d["name"]: d for d in message["destinations"]}
        self.held = None
        self.write({"type": "configured", "names": names})

    def on_resolve(self, message, body):
        reply = self._next("resolve", message)
        if reply is not None:
            self.write({"type": "resolved", "id": message["id"],
                        "addresses": reply.get("addresses", ["93.184.216.34"])})

    def on_open(self, message, body):
        self.held = None
        dest = self.destinations.get(message["dest"])
        if dest is not None and dest["kind"] == "model":
            return self._fail(message["id"], "invalid_request", "check")
        reply = self._next("open", message)
        if reply is not None:
            self.held = (message["id"], message["dest"])
            der = bytes.fromhex(reply.get("der_hex", ""))
            self.write({"type": "opened", "id": message["id"],
                        "address": reply.get("address", message["address"]),
                        "peer_cert_sha256": None}, der)

    def on_close(self, message, body):
        self.held = None
        self.write({"type": "closed", "id": message["id"]})

    def on_exchange(self, message, body):
        self.held = None
        dest = self.destinations.get(message["dest"])
        if dest is not None and not message["target"].startswith(dest["path_prefix"]):
            return self._fail(message["id"], "target_outside_prefix", "check")
        reply = self._next("exchange", message)
        if reply is None:
            return
        data = reply["body"].encode("utf-8") if "body" in reply else b"x" * reply.get("body_size", 0)
        if len(data) > dest["max_response_bytes"]:
            if dest["kind"] == "model":
                return self._fail(message["id"], "response_too_large", "read")
            data = data[:dest["max_response_bytes"]]
        self.write({"type": "response", "id": message["id"], "status": reply.get("status", 200),
                    "headers": reply.get("headers", []), "address": "93.184.216.34",
                    "peer_cert_sha256": None}, data)

    def _uses_held(self, message):
        return self.held == (message["id"], message["dest"])

    def _next(self, kind, message):
        """The scripted reply for this frame, or None once a failure was written for it."""
        if message["dest"] not in self.destinations:
            self._fail(message["id"], "unknown_destination", "check")
            return None
        replies = self.script.get("replies", {}).get(kind) or [{}]
        reply = replies[min(self.used[kind], len(replies) - 1)]
        self.used[kind] += 1
        if "failure" in reply:
            f = reply["failure"]
            self._fail(message["id"], f["code"], f["stage"], f.get("may_have_arrived"))
            return None
        return reply

    def _fail(self, id_, code, stage, arrived=None):
        self.held = None
        self.write({"type": "failure", "id": id_, "code": code, "stage": stage,
                    "may_have_arrived": may_have_arrived(code, stage) if arrived is None else arrived})


if __name__ == "__main__":
    sys.exit(FakeChild(os.environ.get("FAKE_GATEWAY_SCRIPT") or sys.argv[1]).run())
