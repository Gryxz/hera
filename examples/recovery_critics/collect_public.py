"""Explicit Mac-only collection for a NEW trial. The offline HERA command never imports this file."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import tempfile
import time

PUBLIC_SHA = "a82b7dfb32cda67a17c6791c667562cb6adbafbf40983f12286290716c8ffb82"
HERE = Path(__file__).resolve().parent


def public_input():
    data = (HERE / "public.txt").read_bytes()
    if hashlib.sha256(data).hexdigest() != PUBLIC_SHA:
        raise ValueError("public exercise differs from the frozen bytes")
    return data


def collect(reviewer, out):
    data = public_input()
    # A fresh output directory reserves one attempt; retain status even on interrupted import.
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    status = out / "collection.json"
    record = {"reviewer": reviewer, "status": "interrupted", "prompt_sha256": PUBLIC_SHA}
    status.write_text(json.dumps(record))
    env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","TMPDIR","SHELL","LANG") if k in os.environ}
    env.update(PATH="/usr/bin:/bin", DISABLE_AUTOUPDATER="1", CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
    client = shutil.which(reviewer)
    if not client:
        raise ValueError("client unavailable")
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="review-") as tmp:
        def invoke(args, payload=None):
            return subprocess.run(args, input=payload, capture_output=True, cwd=tmp, env=env, timeout=160)

        if reviewer == "claude":
            cmd = [client,"--safe-mode","--tools","","--strict-mcp-config","--setting-sources","",
                   "--disable-slash-commands","--settings",'{"disableClaudeAiConnectors":true}']
            auth = json.loads(invoke(cmd + ["auth","status"]).stdout)
            if not (auth.get("authMethod") == "claude.ai" and auth.get("subscriptionType") == "pro"
                    and auth.get("apiProvider") == "firstParty"):
                raise ValueError("expected a first-party Claude Pro subscription")
            cmd += ["-p","--no-session-persistence","--output-format","json"]
        else:
            # Protect the repo, skill roots and personal project folders from the client itself.
            deny = [HERE.parents[1], *(Path.home()/part for part in (
                "Documents","Desktop",".agents",".codex/skills",".codex/plugins",".codex/memories",
                ".codex/AGENTS.md",".codex/AGENTS.override.md",".codex/rules"))]
            def profile(paths, filename):
                rules = " ".join("(subpath " + json.dumps(str(p)) + ")" for p in paths)
                name = Path(tmp, filename)
                name.write_text("(version 1)\n(allow default)\n(deny file-read* " + rules + ")")
                return ["/usr/bin/sandbox-exec","-f",str(name),client]
            flags = ["--enable","skip_host_skill_discovery","--enable","omit_skill_descriptions",
                     "-c","project_doc_max_bytes=0","-c",'web_search="disabled"']
            for feat in ("apps","plugins","shell_tool","unified_exec","hooks","multi_agent",
                         "multi_agent_v2","shell_snapshot"):
                flags += ["--disable", feat]
            preview = profile(deny, "preview.sb")
            login = invoke(preview + ["login","status"])
            if b"Logged in using ChatGPT" not in login.stdout + login.stderr:
                raise ValueError("expected ChatGPT subscription login")
            probe = invoke(preview + ["debug","prompt-input",*flags,"public probe"])
            if probe.returncode or not probe.stdout or any(s in probe.stdout for s in
                    (b"/Users/",b"SKILL.md",str(HERE).encode())):
                raise ValueError("private context could not be excluded from preview")
            locked = profile(deny + [Path.home()/".codex/config.toml"], "client.sb")
            cmd = locked + ["-a","never","exec","--ignore-user-config","--ignore-rules",
                            "--ephemeral","--skip-git-repo-check","-s","read-only","--json",
                            "-m","gpt-6.2-sol",*flags,"-c",'forced_login_method="chatgpt"',
                            "-c",'model_provider="openai"',"-"]
        start = time.perf_counter()
        try:
            response = invoke(cmd, data)
            record["exit_code"] = response.returncode
            if response.returncode:
                raise ValueError("client failed")
            if reviewer == "claude":
                result = json.loads(response.stdout)
                if result.get("is_error") or result.get("num_turns") != 1:
                    raise ValueError("unexpected Claude result")
                record["estimated_usd"] = result.get("total_cost_usd")
                record["usage"] = {k: result.get("usage", {}).get(k) for k in ("input_tokens","output_tokens")}
                reply = result["result"]
            else:
                rows = [json.loads(line) for line in response.stdout.splitlines()]
                items = [r["item"] for r in rows if r["type"] == "item.completed"]
                record["item_types"] = [i["type"] for i in items if re.fullmatch("[a-z_]{1,40}", i["type"])]
                turns = [r for r in rows if r["type"] == "turn.completed"]
                if len(turns) == 1:
                    record["usage"] = turns[0].get("usage")
                if len(turns) != 1 or any(i["type"] not in ("agent_message","reasoning") for i in items):
                    raise ValueError("unverified Codex item or turn")
                reply = [i["text"] for i in items if i["type"] == "agent_message"][-1]
            if len(reply.encode()) > 16384:
                raise ValueError("oversize reply")
            (out / "reply.raw").write_text(reply)
            record["status"] = "collected"
        finally:
            record["wall_s"] = time.perf_counter() - start
            record["max_child_rss_mib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1048576
            status.write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reviewer", choices=["claude","codex"])
    parser.add_argument("new_output_directory", type=Path)
    args = parser.parse_args()
    collect(args.reviewer, args.new_output_directory)
