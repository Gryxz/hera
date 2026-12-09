"""Explicit Mac-only collection for a NEW trial. The offline HERA command never imports this file."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import re
from uuid import UUID
import shutil
import subprocess
import tempfile
import time

PUBLIC_SHA = "a82b7dfb32cda67a17c6791c667562cb6adbafbf40983f12286290716c8ffb82"
HERE = Path(__file__).resolve().parent


def public_input(trial="recovery"):
    if trial in ("receipt-format-neutral", "receipt-format-adversarial"):
        from examples.receipt_prompt_pair import followup
        followup.validate()
        return followup.packet(trial.removeprefix("receipt-format-"))
    if trial in ("receipt-neutral", "receipt-adversarial"):
        # Import from the repository root through python -m.
        from examples.receipt_prompt_pair.packets import packet, validate
        validate()
        return packet(trial.removeprefix("receipt-"))
    path, digest = {
        "recovery": (HERE / "public.txt", PUBLIC_SHA),
        "printer": (HERE.parent / "receipt_review" / "public.txt", "99627d3ef42144a1cf45f749045808fb5dd1678b936d66e34257474e90ca5a50"),
        "bundle": (HERE.parent / "output_loop" / "public.txt", "fa030b369a4ec791e77f21079e545971b30ad6e2a3b25498f2a7ff188fa21601"),
        "frequency": (HERE.parent / "output_loop" / "frequency_public.txt", "4facb9e975b281c398631a02c1757912f23bca87a606bc2a4e2d4dae89bd421c"),
    }[trial]
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("public exercise differs from the frozen bytes")
    return data


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def codex_reply(data: bytes, record: dict) -> str:
    """Parse one closed, tool-free turn. Persist only fixed diagnostic vocabulary."""
    counts = record["event_counts"] = {}
    try:
        if len(data) > 256 * 1024:
            raise ValueError("stream size")
        phase = "initial"
        active = {}
        finished = set()
        reply = None
        lines = data.splitlines()
        if len(lines) > 256:
            raise ValueError("event count")
        for line in lines:
            row = json.loads(line.decode("utf8"), object_pairs_hook=unique_keys)
            if not isinstance(row, dict):
                raise ValueError("event shape")
            event = row.get("type")
            if event not in ("thread.started", "turn.started", "item.started", "item.completed", "turn.completed"):
                raise ValueError("unknown or failed event")
            counts[event] = counts.get(event, 0) + 1
            if phase == "initial" and event == "thread.started":
                phase = "thread"
            elif phase == "thread" and event == "turn.started":
                phase = "turn"
            elif phase == "turn" and event in ("item.started", "item.completed"):
                item = row.get("item")
                if not isinstance(item, dict):
                    raise ValueError("item shape")
                kind, ident = item.get("type"), item.get("id")
                if kind not in ("agent_message", "reasoning"):
                    raise ValueError("unverified item kind")
                if not isinstance(ident, str) or not 1 <= len(ident) <= 128 or ident in finished:
                    raise ValueError("invalid or repeated item")
                if event == "item.started":
                    if ident in active:
                        raise ValueError("duplicate start")
                    active[ident] = kind
                else:
                    if active.pop(ident, kind) != kind:
                        raise ValueError("item kind changed")
                    finished.add(ident)
                    if kind == "agent_message":
                        text = item.get("text")
                        if reply is not None or not isinstance(text, str) or not text.strip():
                            raise ValueError("ambiguous or empty answer")
                        if len(text.encode("utf8")) > 16384:
                            raise ValueError("answer size")
                        reply = text
            elif phase == "turn" and event == "turn.completed" and not active and reply is not None:
                phase = "done"
                usage = row.get("usage")
                if isinstance(usage, dict):
                    record["usage"] = {key: usage[key] for key in
                                       ("input_tokens", "cached_input_tokens", "output_tokens")
                                       if type(usage.get(key)) is int and 0 <= usage[key] <= 2**53}
            else:
                record["rejected_phase"] = phase
                record["rejected_event"] = event
                if event.startswith("item.") and isinstance(row.get("item"), dict):
                    record["item_kind_tag"] = label_tag(row["item"].get("type"))
                raise ValueError("unexpected event order")
        if phase != "done":
            raise ValueError("incomplete turn")
        return reply
    except (ValueError, RecursionError) as exc:
        # Decoder exceptions may contain input. Keep only our fixed diagnostic labels.
        labels = ("stream size", "event count", "event shape", "unknown or failed event",
                  "item shape", "unverified item kind", "invalid or repeated item",
                  "duplicate start", "item kind changed", "ambiguous or empty answer",
                  "answer size", "unexpected event order", "incomplete turn", "duplicate field")
        reason = str(exc) if str(exc) in labels else "invalid event encoding"
        record.update(status="rejected", reason=reason)
        raise ValueError(reason) from None


def label_tag(label):
    """A fixed-size diagnostic for comparing event labels across synthetic reproductions."""
    if not isinstance(label, str) or not 0 < len(label) <= 64 or not label.isascii():
        return "unclassified"
    return hashlib.sha256(label.encode("ascii")).hexdigest()[:16]


def reject(record, reason):
    record.update(status="rejected", reason=reason)
    raise ValueError(reason)


def claude_result(data, record):
    if len(data) > 262144 or len(data.splitlines()) > 256:
        reject(record, "stream size")
    initialized = False
    render_seen = False
    pieces = []
    final = None
    for line in data.splitlines():
        row = json.loads(line, object_pairs_hook=unique_keys)
        kind = row["type"]
        if final is not None:
            reject(record, "event after result")
        if kind == "system" and row.get("subtype") == "ui_invalidate":
            if (initialized or render_seen or row.get("event") != "ui.render"
                    or set(row) != {"type", "subtype", "event", "uuid", "session_id"}):
                reject(record, "unexpected render notice")
            for key in ("uuid", "session_id"):
                value = row[key]
                if not isinstance(value, str) or str(UUID(value)) != value:
                    reject(record, "invalid notice identifier")
            render_seen = True
        elif kind == "system" and row.get("subtype") == "init" and not initialized:
            if any(row.get(k) != [] for k in ("tools", "mcp_servers")):
                reject(record, "nonempty tool configuration")
            initialized = True
            model = row.get("model")
            if isinstance(model, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", model):
                record["model"] = model
        elif initialized and kind == "system" and row.get("subtype") == "thinking_tokens":
            if set(row) != {"type", "subtype", "uuid", "session_id",
                            "estimated_tokens", "estimated_tokens_delta"}:
                reject(record, "invalid token estimate notice")
            for key in ("uuid", "session_id"):
                value = row[key]
                if not isinstance(value, str) or str(UUID(value)) != value:
                    reject(record, "invalid notice identifier")
            total, delta = row["estimated_tokens"], row["estimated_tokens_delta"]
            if type(total) is not int or type(delta) is not int or not 0 <= delta <= total <= 1_000_000:
                reject(record, "invalid token estimates")
        elif initialized and kind == "assistant":
            for block in row["message"]["content"]:
                if block["type"] == "text":
                    pieces.append(block["text"])
                elif block["type"] not in ("thinking", "redacted_thinking"):
                    reject(record, "unverified assistant item")
        elif initialized and kind == "system" and row.get("subtype") == "api_retry":
            for key in ("attempt", "max_retries", "retry_delay_ms", "error_status"):
                value = row.get(key)
                if type(value) is int and 0 <= value <= 1_000_000:
                    record[key] = value
            reject(record, "upstream retry reported")
        elif initialized and kind == "rate_limit_event":
            continue
        elif initialized and kind == "result" and row.get("subtype") == "success":
            final = row
        else:
            record["rejected_phase"] = "after_init" if initialized else "before_init"
            record["event_tag"] = label_tag(kind)
            record["subtype_tag"] = label_tag(row.get("subtype"))
            reject(record, "unknown Claude event")
    if not final or final.get("is_error") or final.get("num_turns") != 1:
        reject(record, "incomplete Claude turn")
    if not pieces or final["result"] != "".join(pieces):
        reject(record, "ambiguous answer")
    return final


def preview_isolated(probe, source_root):
    if probe.returncode or not probe.stdout or any(marker in probe.stdout for marker in
            (b"/Users/", b"SKILL.md", str(source_root).encode())):
        return False
    try:
        rows = json.loads(probe.stdout, object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        return False
    return (isinstance(rows, list) and bool(rows)
            and all(isinstance(row, dict) and row.get("type") == "message"
                    and "tools" not in row for row in rows)
            and rows[-1].get("role") == "user"
            and rows[-1].get("content") == [{"type": "input_text", "text": "public probe"}])


def collect(reviewer, out, trial="recovery", *, claude_model=None):
    if claude_model is not None and (reviewer != "claude" or claude_model != "sonnet"):
        raise ValueError("the explicit model option requires Claude Sonnet")
    if trial.startswith("receipt-format-") and reviewer != "claude":
        raise ValueError("format follow-up is Claude only")
    data = public_input(trial)
    # A fresh output directory reserves one attempt; retain status even on interrupted import.
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    status = out / "collection.json"
    record = {"reviewer": reviewer, "status": "interrupted", "prompt_sha256": hashlib.sha256(data).hexdigest()}
    if trial.startswith("receipt-"):
        from examples.receipt_prompt_pair.fixture import BUDGET
        from examples.receipt_prompt_pair import followup, packets
        format_followup = trial.startswith("receipt-format-")
        protocol = followup if format_followup else packets
        prefix = "receipt-format-" if format_followup else "receipt-"
        record.update(arm=trial.removeprefix(prefix), protocol_sha256=protocol.PROTOCOL_SHA256,
                      budget_per_case=BUDGET)
        if reviewer == "codex":
            record["model"] = "gpt-6.2-sol"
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
            if claude_model is not None:
                cmd += ["--model", claude_model]
            cmd += ["-p","--no-session-persistence","--verbose","--output-format","stream-json"]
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
                     "-c","project_doc_max_bytes=0","-c",'web_search="disabled"',
                     "-c","suppress_unstable_features_warning=true"]
            for feat in ("apps","plugins","shell_tool","unified_exec","hooks","multi_agent",
                         "multi_agent_v2","shell_snapshot","incremental_tools"):
                flags += ["--disable", feat]
            preview = profile(deny, "preview.sb")
            login = invoke(preview + ["login","status"])
            if b"Logged in using ChatGPT" not in login.stdout + login.stderr:
                raise ValueError("expected ChatGPT subscription login")
            probe = invoke(preview + ["debug","prompt-input",*flags,"public probe"])
            if not preview_isolated(probe, HERE):
                record.update(status="blocked_before_submission", reason="preview exclusion check")
                status.write_text(json.dumps(record))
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
                result = claude_result(response.stdout, record)
                if claude_model is not None and not record.get("model", "").startswith("claude-sonnet-"):
                    reject(record, "Claude did not report a Sonnet model")
                if result.get("is_error") or result.get("num_turns") != 1:
                    raise ValueError("unexpected Claude result")
                record["estimated_usd"] = result.get("total_cost_usd")
                record["usage"] = {k: result.get("usage", {}).get(k) for k in ("input_tokens","output_tokens")}
                reply = result["result"]
            else:
                reply = codex_reply(response.stdout, record)
            if len(reply.encode()) > 16384:
                raise ValueError("oversize reply")
            (out / "reply.raw").write_text(reply)
            record["status"] = "collected"
        except (ValueError, TypeError, KeyError, RecursionError):
            record.setdefault("reason", "invalid client stream or result")
            record["status"] = "rejected"
            raise ValueError(record["reason"]) from None
        finally:
            record["wall_s"] = time.perf_counter() - start
            record["max_child_rss_mib"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1048576
            status.write_text(json.dumps(record, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reviewer", choices=["claude","codex"])
    parser.add_argument("new_output_directory", type=Path)
    parser.add_argument("--trial", choices=["recovery","printer","bundle","frequency","receipt-neutral","receipt-adversarial",
                                            "receipt-format-neutral","receipt-format-adversarial"], default="recovery")
    parser.add_argument("--claude-model", choices=["sonnet"])
    args = parser.parse_args()
    collect(args.reviewer, args.new_output_directory, args.trial, claude_model=args.claude_model)
