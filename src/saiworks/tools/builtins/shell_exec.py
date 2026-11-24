from __future__ import annotations

import selectors
from contextlib import nullcontext
from threading import RLock
import os
import re
import shlex
import subprocess
import time
from pathlib import Path

from ...types import ToolAction, ToolResult
from ..base import SimpleTool, ToolContext
from ..process_lifecycle import OwnedProcess, supports_process_groups
from ..shared import ResolvedPath, clip, format_process_output, path_error, resolve_workspace_path, retarget, schema
from ..summary import process_result_summary

MAX_MARKER_TRAILER_BYTES = 8_192
PROCESS_STOP_GRACE_SECONDS = 0.5


def tool() -> SimpleTool:
    return SimpleTool(
        name="shell_exec",
        tracks_effects=True,
        uses_persistent_shell=True,
        description="Execute a shell command in the workspace and return stdout, stderr, and exit code.",
        arguments={
            "command": "Command to execute.",
            "cwd": "Optional workspace-relative working directory.",
            "timeout": "Timeout in seconds. Defaults to 30.",
        },
        input_schema=schema(
            {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout": {"type": "number", "minimum": 0.001, "maximum": 3600},
            },
            required=["command"],
        ),
        risk_level="execute",
        handler=run,
        summarizer=process_result_summary,
    )


def working_directory(action: ToolAction, context: ToolContext) -> ResolvedPath | ToolResult:
    """Resolve the execution directory without creating or running a shell."""
    existing = context.state.get("shell_session")
    reusable = (isinstance(existing, ShellSession) and not existing.closed
                and not existing._process_owner.leader_exited() and existing.context.cwd == context.cwd)
    same_workspace = context.state.get('shell_resume_workspace') == context.cwd
    default_cwd = context.state.get('shell_resume_cwd', '.') if not reusable and same_workspace else '.'
    cwd = resolve_workspace_path(context, action.arguments.get("cwd", default_cwd))
    if isinstance(cwd, ToolResult):
        return retarget(cwd, action.name)
    if reusable and "cwd" not in action.arguments:
        return resolve_workspace_path(context, existing.cwd)
    return cwd


def run(action: ToolAction, context: ToolContext) -> ToolResult:
    cwd = working_directory(action, context)
    if isinstance(cwd, ToolResult):
        return retarget(cwd, action.name)
    if error := path_error(action, cwd, "directory"):
        return error
    if error := _shell_cd_error(action, context, cwd.path):
        return error
    if context.effect_tracker is not None:
        context.effect_tracker.begin()
    session = _shell_session(context, cwd.path)
    timeout = float(action.arguments.get("timeout", 30))
    result = session.run(
        str(action.arguments["command"]),
        cwd.path,
        timeout=timeout,
        reset_cwd="cwd" in action.arguments,
    )
    if result.error_code == "path_outside_workspace":
        result.name = action.name
        return result
    return retarget(result, action.name)


class ShellSession:
    def __init__(self, context: ToolContext, cwd: Path) -> None:
        self.context = context
        self.cwd = cwd
        self._lifecycle_lock = RLock()
        self._closed = False
        # A reused Bash can contain DEBUG traps or overridden builtins. Its
        # diagnostic output cannot prove that lookup itself had no side effects.
        self._lookup_proof_safe = not any(
            key in {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS"} or key.startswith("BASH_FUNC_")
            for key in os.environ
        )
        self.process = self._start(cwd)

    @property
    def closed(self) -> bool:
        return self._closed

    def run(self, command: str, cwd: Path, *, timeout: float, reset_cwd: bool = False) -> ToolResult:
        with self._lifecycle_lock:
            if self._closed:
                raise KeyboardInterrupt
            if self._process_owner.leader_exited():
                self.close()
                return ToolResult("command", False, "persistent shell exited before command dispatch", "shell_protocol_error")

            if (exit_code := _standalone_exit_code(command)) is not None:
                return ToolResult(
                    name="command",
                    success=exit_code == 0,
                    output=format_process_output("", "", exit_code),
                    error_code=None if exit_code == 0 else "nonzero_exit",
                    metadata={"exit_code": exit_code, "stdout": "", "stderr": "", "cwd": str(self.cwd)},
                )

            setup = ""
            if reset_cwd and cwd != self.cwd:
                quoted_cwd = shlex.quote(str(cwd))
                setup = f"cd {quoted_cwd} || exit $?\n"

            marker = f"__SAIWORKS_DONE_{time.monotonic_ns()}__"
            skipped_marker = marker.replace("_DONE_", "_NOT_DISPATCHED_")
            # Only literal simple commands are eligible. Never infer absence from
            # status 127 after executing arbitrary shell syntax.
            literal = re.fullmatch(r"[A-Za-z0-9_./-]+(?:[ \t]+[A-Za-z0-9_./-]+)*", command)
            dispatch = command
            proof_eligible = bool(literal) and self._lookup_proof_safe
            self._lookup_proof_safe = False
            if proof_eligible:
                executable = shlex.quote(command.split()[0])
                dispatch = (
                    f"if builtin type -t -- {executable} >/dev/null 2>&1 "
                    "|| builtin type -t -- command_not_found_handle >/dev/null 2>&1; then\n"
                    f"{command}\nelse\n"
                    f"printf '%s\\n' {shlex.quote(skipped_marker)}\n"
                    f"printf '%s\\n' {shlex.quote(command.split()[0] + ': command not found')}\n"
                    "(exit 127)\nfi"
                )
            wrapped = (
                f"{setup}{dispatch}\n"
                "__saiworks_status=$?\n"
                f"printf '\\n{marker}:%s:%s\\n' \"$__saiworks_status\" \"$PWD\"\n"
            )
            assert self.process.stdin is not None
            self.process.stdin.write(wrapped.encode("utf-8"))
            self.process.stdin.flush()

        output, timed_out, truncated = self._read_until_marker(marker, timeout)
        if timed_out:
            truncated = truncated or len(output.encode("utf-8")) > self.context.max_output_bytes
            self.close()
            return ToolResult(
                name="command",
                success=False,
                output=format_process_output(clip(output, self.context.max_output_bytes), "", None),
                error_code="timeout",
                metadata={
                    "timeout": timeout,
                    "stdout": clip(output, self.context.max_output_bytes),
                    "stderr": "",
                    "truncated": truncated,
                },
            )

        stdout, exit_code, reported_cwd = self._split_marker(output, marker)
        truncated = truncated or len(stdout.encode("utf-8")) > self.context.max_output_bytes
        if exit_code is None or reported_cwd is None:
            self.close()
            return ToolResult(
                name="command",
                success=False,
                output="persistent shell returned an invalid command marker",
                error_code="shell_protocol_error",
                metadata={"stdout": clip(output, self.context.max_output_bytes), "stderr": "", "truncated": truncated},
            )

        cwd_check = resolve_workspace_path(self.context, reported_cwd)
        if isinstance(cwd_check, ToolResult):
            self.close()
            cwd_check.name = "command"
            cwd_check.output = f"persistent shell cwd escaped the authorized workspace: {reported_cwd}"
            return cwd_check

        if proof_eligible and stdout.splitlines()[:1] == [skipped_marker] and exit_code == 127:
            # This marker is emitted only by our no-dispatch branch. Tool output
            # metadata and ordinary nonzero exits cannot supply this proof.
            if self.context.effect_tracker is not None:
                self.context.effect_tracker.confirm_not_dispatched()
            self._lookup_proof_safe = True
            stdout = "\n".join(stdout.splitlines()[1:]) + "\n"

        self.cwd = cwd_check.path
        stdout = clip(stdout, self.context.max_output_bytes)
        return ToolResult(
            name="command",
            success=exit_code == 0,
            output=format_process_output(stdout, "", exit_code),
            error_code=None if exit_code == 0 else "nonzero_exit",
            metadata={
                "exit_code": exit_code,
                "stdout": stdout,
                "stderr": "",
                "cwd": str(self.cwd),
                "truncated": truncated,
            },
        )

    def close(self) -> None:
        with self._lifecycle_lock:
            self._closed = True
            self._process_owner.close(PROCESS_STOP_GRACE_SECONDS)

    def _start(self, cwd: Path):
        owns_group = supports_process_groups()
        process = subprocess.Popen(
            ["bash", "--noprofile", "--norc"],
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            start_new_session=owns_group,
        )
        self._process_owner = OwnedProcess(process, owns_group=owns_group)
        return process

    def _read_until_marker(self, marker: str, timeout: float) -> tuple[str, bool, bool]:
        assert self.process.stdout is not None
        marker_bytes = marker.encode("utf-8")
        selector = selectors.DefaultSelector()
        selector.register(self.process.stdout, selectors.EVENT_READ)
        deadline = time.monotonic() + timeout
        capture_limit = max(1, self.context.max_output_bytes) + MAX_MARKER_TRAILER_BYTES
        output = bytearray()
        trailer = bytearray()
        truncated = False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return bytes(output).decode("utf-8", errors="replace"), True, truncated
                events = selector.select(remaining)
                if not events:
                    return bytes(output).decode("utf-8", errors="replace"), True, truncated
                chunk = os.read(self.process.stdout.fileno(), 4096)
                if not chunk:
                    break
                trailer.extend(chunk)
                if len(trailer) > MAX_MARKER_TRAILER_BYTES:
                    del trailer[:-MAX_MARKER_TRAILER_BYTES]

                remaining_capacity = capture_limit - len(output)
                if remaining_capacity > 0:
                    output.extend(chunk[:remaining_capacity])
                if len(chunk) > remaining_capacity:
                    truncated = True

                if marker_bytes not in trailer:
                    continue
                if not truncated:
                    return bytes(output).decode("utf-8", errors="replace"), False, False

                marker_start = trailer.index(marker_bytes)
                marker_end = trailer.find(b"\n", marker_start)
                if marker_end == -1:
                    continue
                output.extend(b"\n...truncated...\n")
                output.extend(trailer[marker_start : marker_end + 1])
                return bytes(output).decode("utf-8", errors="replace"), False, True
        finally:
            selector.close()
        return bytes(output).decode("utf-8", errors="replace"), False, truncated

    def _split_marker(self, output: str, marker: str) -> tuple[str, int | None, str | None]:
        lines = output.splitlines()
        for index, line in enumerate(lines):
            if not line.startswith(marker + ":"):
                continue
            _, raw_code, reported_cwd = line.split(":", 2)
            try:
                exit_code = int(raw_code)
            except ValueError:
                return "\n".join(lines[:index]), None, None
            stdout = "\n".join(lines[:index])
            if stdout:
                stdout += "\n"
            return stdout, exit_code, reported_cwd
        return output, None, None


def _shell_session(context: ToolContext, cwd: Path) -> ShellSession:
    guard = context.resource_guard() if context.resource_guard is not None else nullcontext()
    with guard:
        existing = context.state.get("shell_session")
        if isinstance(existing, ShellSession) and not existing.closed:
            if existing.context.cwd != context.cwd or existing._process_owner.leader_exited():
                existing.close()
                session = ShellSession(context, cwd)
                context.state["shell_session"] = session
                return session
            existing.context = context
            return existing
        session = ShellSession(context, cwd)
        context.state["shell_session"] = session
        return session


def _shell_cd_error(action: ToolAction, context: ToolContext, cwd_path) -> ToolResult | None:
    command = str(action.arguments["command"])
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return None

    command_start = True
    for index, token in enumerate(tokens):
        if token in {"&&", "||", ";", "|", "&", "(", "{", "then", "do"}:
            command_start = True
            continue
        if not command_start:
            continue
        command_start = False
        if token in {"if", "while", "until", "!"}:
            command_start = True
            continue
        if token != "cd":
            continue

        target = tokens[index + 1] if index + 1 < len(tokens) else "~"
        if target in {"&&", "||", ";"}:
            target = "~"
        if target == "-":
            return ToolResult(
                name=action.name,
                success=False,
                output="shell cd target is not deterministic within the workspace: cd -",
                error_code="path_outside_workspace",
                metadata={"command": command, "workspace": str(context.cwd)},
            )
        if _has_shell_expansion(target):
            return ToolResult(
                name=action.name,
                success=False,
                output=f"shell cd target is not deterministic within the workspace: cd {target}",
                error_code="path_outside_workspace",
                metadata={"command": command, "workspace": str(context.cwd)},
            )

        target_path = Path(target).expanduser()
        raw_target = str(target_path if target_path.is_absolute() else cwd_path / target)
        resolved = resolve_workspace_path(context, raw_target)
        if isinstance(resolved, ToolResult):
            resolved.name = action.name
            resolved.output = (
                f"shell command attempts to change directory outside the current workspace: cd {target}. "
                "Run the session from that project directory or pass an in-workspace cwd."
            )
            resolved.metadata["command"] = command
            return resolved

    return None


def _has_shell_expansion(value: str) -> bool:
    return any(marker in value for marker in ("$", "`"))


def _standalone_exit_code(command: str) -> int | None:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    if not tokens or tokens[0] != "exit" or len(tokens) > 2:
        return None
    if len(tokens) == 1:
        return 0
    try:
        return int(tokens[1])
    except ValueError:
        return 2
