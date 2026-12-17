# Copyright (c) 2026 Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Repository-owned Codex host adapter for the pinned skillgauge revision.

Runs real Codex CLI tasks; translates their JSONL evidence for skillgauge.
Judging uses the same OpenAI model through a tool-free Responses request.
No upstream source is patched. Routing and staleness are outside this adapter.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

from skillgauge import deadline, harness as harnesses
from skillgauge.harness import CompletionError, Harness, RunSpec


class Codex(Harness):
    name = "codex"
    binary = "codex"
    skills_dir = ".agents/skills"
    has_skill_tool = False
    default_model = "gpt-6.2-sol"
    credentials = ("CODEX_API_KEY",)

    def __init__(self, api_key: str, state_dir: str):
        self._api_key = api_key
        self._state_dir = Path(state_dir)

    def command(self, spec: RunSpec) -> list[str]:
        if spec.tool_free:
            raise NotImplementedError("Tool-free judging uses complete(), never a command with shell tools.")
        if spec.extra_flags:
            raise ValueError("This adapter does not accept extra CLI permission flags.")
        return [
            self.binary, "--ask-for-approval", "never", "exec",
            "--json", "--ephemeral", "--ignore-user-config",
            "--skip-git-repo-check", "--sandbox", "danger-full-access",
            "--model", self.resolve_model(spec.model),
            "--config", "model_reasoning_effort=" + json.dumps(spec.effort or "medium"),
            # Preserve FLM paths while keeping credentials out of executed shells.
            "--config", 'shell_environment_policy.exclude=["*KEY*","*TOKEN*","*SECRET*"]',
            "--cd", spec.workspace, "-",
        ]

    def env(self, spec: RunSpec) -> dict[str, str]:
        # A separate CLI home per workspace; FLM's user/model directories stay intact.
        digest = hashlib.sha256(spec.workspace.encode("utf-8")).hexdigest()[:20]
        home_dir = Path(spec.config_dir) if spec.config_dir else self._state_dir / digest
        home_dir.mkdir(parents=True, exist_ok=True)
        return {"CODEX_HOME": str(home_dir), "CODEX_API_KEY": self._api_key}

    def host_command(self, spec: RunSpec) -> list[str]:
        # The upstream host engine does not reject a nonzero child exit itself.
        # Keep that fact observable even if the CLI printed an earlier completion.
        return [sys.executable, str(Path(__file__).resolve()), "_exec", *super().host_command(spec)]

    def complete(self, prompt: str, model: str | None, timeout: float = 180.0) -> str:
        """Give the judge text evidence with no shell, tools, or agent session."""
        bound = deadline.active()
        if bound is not None:
            timeout = min(timeout, bound.remaining())
        if timeout <= 0:
            raise CompletionError("Evaluation deadline reached before judging.")
        payload = {
            "model": self.resolve_model(model), "input": prompt,
            "tools": [], "store": False, "reasoning": {"effort": "medium"},
            "max_output_tokens": 4096,
        }
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Authorization": "Bearer " + self._api_key, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            # Do not echo provider payloads or credentials into public Actions logs.
            raise CompletionError(f"OpenAI judge returned HTTP {error.code}; check API access, model permissions and quota.") from None
        except (OSError, ValueError) as error:
            raise CompletionError(f"OpenAI judge request failed ({type(error).__name__}).") from None
        if not isinstance(result, dict) or result.get("status") != "completed":
            raise CompletionError("OpenAI judge did not complete; no passing verdict was inferred.")
        answer = "\n".join(
            part["text"]
            for item in result.get("output", []) if isinstance(item, dict) and item.get("type") == "message"
            for part in item.get("content", []) if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str)
        )
        if not answer.strip():
            raise CompletionError("OpenAI judge returned no text verdict.")
        return answer

    def normalizer(self):
        # State belongs to one CLI invocation, never shared by concurrent cases.
        last_text = ""
        final_text = ""
        pending: dict[str, dict] = {}
        completed: set[str] = set()
        terminal = False

        def tool_events(item: dict) -> list[dict]:
            kind = item.get("type")
            if kind == "command_execution":
                name, arguments = "Bash", {"command": item.get("command", "")}
                content = json.dumps({
                    "output": item.get("aggregated_output", ""),
                    "exit_code": item.get("exit_code"), "status": item.get("status"),
                }, ensure_ascii=False)
            elif kind in {"file_change", "mcp_tool_call", "web_search", "tool_call", "collab_tool_call"}:
                name = kind
                arguments = {key: value for key, value in item.items() if key not in {"id", "result", "error"}}
                content = json.dumps(item, ensure_ascii=False)
            else:
                return []
            call_id = str(item.get("id", "unknown"))
            return [
                {"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "id": call_id, "name": name, "input": arguments}
                ]}},
                {"type": "user", "message": {"content": [
                    {"type": "tool_result", "tool_use_id": call_id, "content": content}
                ]}},
            ]

        def normalize(event):
            nonlocal last_text, final_text, terminal
            if not isinstance(event, dict):
                return []
            kind = event.get("type")
            if kind in {"turn.failed", "error"}:
                detail = event.get("error", event.get("message", "Codex execution failed."))
                raise RuntimeError(f"Codex did not finish successfully: {detail}")
            if terminal:
                return []
            item = event.get("item")
            if kind == "item.started" and isinstance(item, dict) and isinstance(item.get("id"), str):
                pending[item["id"]] = item
            if kind == "item.completed" and isinstance(item, dict):
                call_id = item.get("id")
                if not isinstance(call_id, str) or call_id in completed:
                    return []
                completed.add(call_id)
                item = {**pending.pop(call_id, {}), **item}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    last_text = item["text"]
                    if item.get("phase") == "final_answer":
                        final_text = last_text
                    return []
                return tool_events(item)
            if kind != "turn.completed":
                return []
            terminal = True
            events = []
            # A command without a completion remains evidence of an unfinished attempt.
            for unfinished in pending.values():
                events.extend(tool_events(unfinished))
            usage = event.get("usage")
            if isinstance(usage, dict):
                cached = max(0, int(usage.get("cached_input_tokens", 0)))
                events.append({"type": "assistant", "message": {"content": [], "usage": {
                    "input_tokens": max(0, int(usage.get("input_tokens", 0)) - cached),
                    "cache_read_input_tokens": cached,
                    "output_tokens": max(0, int(usage.get("output_tokens", 0))),
                }}})
            events.append({"type": "result", "subtype": "success", "is_error": False,
                           "result": final_text or last_text})
            return events

        return normalize


def execute_cli(argv):
    """Stream actual CLI evidence and fail closed on a broken/incomplete stream."""
    succeeded = False
    try:
        process = subprocess.Popen(
            argv, stdin=sys.stdin, stdout=subprocess.PIPE, stderr=None,
            text=True, encoding="utf-8", errors="replace", shell=False,
        )
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "turn.completed":
                succeeded = True
        code = process.wait()
    except OSError as error:
        print(json.dumps({"type": "error", "message": f"Cannot start Codex ({type(error).__name__})."}), flush=True)
        return 1
    if code or not succeeded:
        print(json.dumps({"type": "error", "message": f"Codex exited with code {code}; successful completion observed: {succeeded}."}), flush=True)
        return code or 1
    return 0


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "behavioral":
        raise SystemExit("This adapter supports the behavioral command only; use upstream skillgauge for structure checks.")
    api_key = os.environ.pop("CODEX_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("Set the OPENAI_API_KEY repository secret; the workflow supplies it as CODEX_API_KEY to this step.")
    # Prevent an inherited key from reaching dependency installers or grading subprocesses.
    os.environ.pop("OPENAI_API_KEY", None)
    with tempfile.TemporaryDirectory(prefix="local-ocr-codex-") as state_dir:
        harnesses.register(Codex(api_key, state_dir))
        from skillgauge.cli import main as evaluate
        print("Agent: Codex CLI. Judge: tool-free OpenAI Responses API (same model).", flush=True)
        return evaluate([*args, "--harness", "codex", "--engine", "host"])


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if sys.argv[1:2] == ["_exec"]:
        raise SystemExit(execute_cli(sys.argv[2:]))
    raise SystemExit(main())
