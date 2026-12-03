from __future__ import annotations

import json
import time
from collections.abc import Generator, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..observations import observation_for
from ..types import ToolAction, ToolResult, UserRequest
from ..tools.base import ExecutionPhase, ToolExecution
from .permissions import PermissionContext
from .results import ResultRecorder
from .run_state import RunState
from .session import SessionContext
from .continuation import WaitRequested


@dataclass(frozen=True, slots=True)
class ActionEnvironment:
    """Only the services needed to admit and execute a model action."""

    tools: object
    guardrails: object
    logger: object
    progress_reporter_provider: Callable[[], object]
    capability_warehouse: object
    approval_callback_provider: Callable[[], object]
    execution_context: object
    raise_if_cancelled: Callable[[], None]
    non_retryable_error_codes: frozenset[str]
    non_resource_control_tools: frozenset[str]
    max_duplicate_skips: int
    context_loaders: tuple = ()

    @property
    def progress_reporter(self):
        return self.progress_reporter_provider()

    @property
    def approval_callback(self):
        return self.approval_callback_provider()


@dataclass(frozen=True, slots=True)
class ToolCall:
    action: ToolAction
    cwd: str
    allowed_roots: list[str]
    parallel_allowed: bool = False
    count_action: bool = True


class ActionFlow:
    """Process one model turn's actions in the existing security-check order.

    ToolRegistry owns real execution logging. This flow owns the single
    projection of each returned or synthetic result into the run session.
    Action generators pause only at a tool call, allowing admission and result
    handling to stay on this thread while the registry isolates safe read handlers.
    """

    def __init__(
        self,
        environment: ActionEnvironment,
        request: UserRequest,
        session: SessionContext,
        permissions: PermissionContext,
        state: RunState,
        visible_names: set[str],
        recorder: ResultRecorder,
    ) -> None:
        self.environment = environment
        self.request = request
        self.session = session
        self.permissions = permissions
        self.state = state
        self.visible_names = visible_names
        self.recorder = recorder
        self.results: list[ToolResult] = []
        self._admission_records: list | None = None
        self.needs_replan = False

    def process(self, actions: Iterable[ToolAction]) -> list[ToolResult]:
        actions = list(actions)
        pending = []
        pending_keys = set()
        admitted_steps = []
        supports = getattr(self.environment.tools, "can_batch_read", None)
        batch = getattr(self.environment.tools, "execute_read_batch", None)
        try:
            for index, action in enumerate(actions):
                self.environment.raise_if_cancelled()
                if self.needs_replan:
                    result = ToolResult(action.name, False,
                        'Not dispatched: review newly discovered project rules and replan this action.',
                        'progress_required', {'skipped': True})
                    self._attach_action_metadata(result, action)
                    self._record(result, synthetic=True)
                    continue
                replan = getattr(self.environment.tools, 'requires_state_replan', None)
                if callable(replan) and replan(action):
                    self._flush_reads(pending)
                    for deferred_action in actions[index:]:
                        result = ToolResult(deferred_action.name, False,
                            'This action was not dispatched: the persistent Shell environment was reset while waiting. '
                            'The checkpoint records its last known directory; variables and functions were not restored. '
                            'Use these facts to adjust the remaining actions or summarize. No previous command was replayed.',
                            'progress_required', {'skipped': True})
                        self._attach_action_metadata(result, deferred_action)
                        self._record(result, synthetic=True)
                    self.needs_replan = True
                    break
                key = self._action_key(action)
                eligible = callable(supports) and callable(batch) and supports(
                    action, cwd=self._task_workspace_root(self.request, self.session),
                    allowed_roots=self.permissions.workspace_roots(scopes={"run", "session"}),
                )
                if not eligible or key in pending_keys or len(pending) == 4:
                    self._flush_reads(pending)
                    pending_keys.clear()
                    self.environment.raise_if_cancelled()
                steps = self._process_one(action)
                admitted_steps.append(steps)
                # Admission may reject an action. Delay its result until preceding reads commit.
                deferred = []
                self._admission_records = deferred
                try:
                    call = next(steps, None)
                finally:
                    self._admission_records = None
                if call is None:
                    self._flush_reads(pending)
                    pending_keys.clear()
                    for result, synthetic, refresh in deferred:
                        self._record(result, synthetic=synthetic, refresh=refresh)
                elif eligible and call.parallel_allowed:
                    pending.append((steps, call))
                    pending_keys.add(key)
                else:
                    self._flush_reads(pending)
                    pending_keys.clear()
                    self._drive_steps(steps, call)
            self._flush_reads(pending)
        except WaitRequested as waiting:
            self._flush_reads(pending)
            waiting.remaining_actions = actions[index:]
            raise
        finally:
            for steps in admitted_steps:
                steps.close()
        return self.results

    def _drive_steps(self, steps, call, outcome=None) -> None:
        try:
            while True:
                if outcome is None:
                    try:
                        if call.count_action:
                            self.state.real_tool_actions += 1
                        outcome = self._call_tool(call.action, cwd=call.cwd, allowed_roots=call.allowed_roots)
                    except BaseException as error:
                        outcome = error
                call = steps.throw(outcome) if isinstance(outcome, BaseException) else steps.send(outcome)
                outcome = None
        except StopIteration:
            return
        finally:
            steps.close()

    def _flush_reads(self, pending) -> None:
        if not pending:
            return
        self.environment.raise_if_cancelled()
        entries = list(pending)
        pending.clear()
        started = None
        previous_seconds = self.state.tool_seconds
        try:
            if len(entries) == 1:
                self._drive_steps(*entries[0])
                return
            calls = [(call.action, call.cwd, call.allowed_roots) for _, call in entries]
            started = time.monotonic()
            def before_dispatch():
                self.environment.raise_if_cancelled()
                self.state.real_tool_actions += len(entries)

            outcomes = self.environment.tools.execute_read_batch(calls, before_dispatch=before_dispatch)
            first_error = None
            for (steps, call), outcome in zip(entries, outcomes):
                try:
                    self._drive_steps(steps, call, outcome)
                except BaseException as error:
                    if first_error is None:
                        first_error = error
            if first_error is not None:
                raise first_error
        finally:
            for steps, _ in entries:
                steps.close()
            if started is not None:
                self.state.tool_seconds = previous_seconds + max(0.0, time.monotonic() - started)

    def _record(self, result: ToolResult, *, synthetic: bool = False, refresh: bool = False) -> None:
        notebook = getattr(self.environment.tools, "internal_notebook_for", lambda name:None)(result.name)
        if notebook is not None:
            result.metadata["_notebook_control"] = True
            refresh = False
        else:
            result.metadata.pop("_notebook_control", None)
        if self._admission_records is not None:
            self._admission_records.append((result, synthetic, refresh))
            return
        if notebook is not None:
            notebook.binding.record_result(result)
        self.recorder.record(result, synthetic=synthetic, refresh_workspace=refresh)
        self.results.append(result)

    def _process_one(self, action: ToolAction) -> Generator:
        services = self.environment
        state = self.state
        cwd = self._task_workspace_root(self.request, self.session)
        if action.name == "workspace_open":
            state.clear_action_cache()

        if action.name not in self.visible_names:
            definition = services.tools.definition_for(action.name)
            result = self._delegated_effect_problem(definition, self.request)
            if result is None:
                result = ToolResult(
                    name=action.name,
                    success=False,
                    output=(
                        f"tool was not visible at the start of this model turn: {action.name}. "
                        "A newly activated capability can be used on the next model turn."
                    ),
                    error_code="tool_not_visible_this_turn",
                )
            self._attach_action_metadata(result, action)
            self._record(result, synthetic=True)
            return

        key = self._action_key(action)
        notebook = getattr(services.tools, "internal_notebook_for", lambda name:None)(action.name)
        previous = None if notebook is not None else state.completed_actions.get(key)
        cache_check = getattr(services.tools, "cached_result_valid", None)
        if previous is not None:
            observation = observation_for(previous)
            invisible = (
                previous.success
                and previous.metadata.get("execution_risk") == "read"
                and self.session.visible_observations is not None
                and (observation is None or observation.identifier not in self.session.visible_observations)
            )
            if invisible or (
                callable(cache_check) and not cache_check(previous=previous, action=action, cwd=cwd)
            ):
                state.completed_actions.pop(key, None)
                state.duplicate_counts.pop(key, None)
                previous = None
        if previous is not None:
            count = state.duplicate_counts.get(key, 0) + 1
            state.duplicate_counts[key] = count
            state.duplicate_skips += 1
            result = self._duplicate_result(action, previous, count)
            if services.progress_reporter:
                services.progress_reporter.tool_skipped(action, "duplicate skipped")
            self._record(result, synthetic=True)
            return

        preflight = getattr(services.tools, "preflight", None)
        if callable(preflight):
            result = preflight(
                action,
                cwd=cwd,
                allowed_roots=self.permissions.workspace_roots(scopes={"run", "session"}),
            )
            if result is not None:
                self._attach_action_metadata(result, action)
                if services.progress_reporter:
                    services.progress_reporter.tool_skipped(action, "blocked by preflight")
                self._record(result, synthetic=True)
                if result.error_code in services.non_retryable_error_codes and notebook is None:
                    state.completed_actions[key] = result
                return

        definition = services.tools.definition_for(action.name)
        result = self._delegated_scope_problem(action, definition, self.request)
        if result is not None:
            self._attach_action_metadata(result, action)
            self._record(result, synthetic=True)
            state.completed_actions[key] = result
            return

        if notebook is None and self._project_rules_require_replan(action, cwd):
            return

        decision = (services.guardrails.check_notebook(action, notebook) if notebook is not None
                    else services.guardrails.check(action, definition))
        pending_approval = services.execution_context.pending_approval_action
        matches_pending = pending_approval == (
            action.name, action.arguments,
            self._task_workspace_root(self.request, self.session), decision.risk_level,
        )
        if decision.requires_confirmation or (decision.allowed and matches_pending):
            approval_key = (cwd, decision.risk_level, key)
            approval = (
                True
                if self._approval_remembered(approval_key, state.approved_actions)
                else self._approval_decision(action, decision.reason, decision.risk_level)
            )
            if approval is not True:
                result = ToolResult(
                    name=action.name,
                    success=False,
                    output="Tool execution was declined by the user." if approval is False else decision.reason,
                    error_code="approval_denied" if approval is False else "approval_required",
                )
                if services.progress_reporter:
                    services.progress_reporter.tool_skipped(action, "denied by user")
                self._attach_action_metadata(result, action)
                self._record(result, synthetic=True)
                return
            if self._project_rules_require_replan(action, cwd):
                return
            if decision.risk_level != "destructive" and services.execution_context.interaction_handler is None:
                state.approved_actions.add(approval_key)
        elif not decision.allowed:
            result = ToolResult(
                name=action.name,
                success=False,
                output=decision.reason,
                error_code=decision.error_code or "blocked_by_policy",
            )
            if services.progress_reporter:
                services.progress_reporter.tool_skipped(action, f"blocked: {decision.reason}")
            self._attach_action_metadata(result, action)
            self._record(result)
            return

        started = time.monotonic()
        try:
            result, action_id, phase = yield from self._execute_action(
                action, cwd, self.permissions, self.session, decision.risk_level,
            )
        finally:
            state.tool_seconds += max(0.0, time.monotonic() - started)
        self._record(result, refresh=True)
        if notebook is None and (result.success or result.error_code in services.non_retryable_error_codes):
            if result.success and self._may_mutate_workspace(decision.risk_level):
                state.clear_action_cache()
                if "workspace_change" in result.metadata.get("evidence", []):
                    state.progress_recovery_sent = False
            state.completed_actions[key] = result
        if action_id is not None:
            services.execution_context.action_journal.finish(
                action_id, result, known_not_started=phase is ExecutionPhase.NOT_STARTED,
            )

    def _project_rules_require_replan(self, action: ToolAction, cwd: str) -> bool:
        roots = self.permissions.workspace_roots(scopes={"run", "session"})
        describe = getattr(self.environment.tools, 'rule_context_action', None)
        context_action = describe(action, cwd=cwd, allowed_roots=roots) if callable(describe) else action
        for loader in self.environment.context_loaders:
            discover = getattr(loader, "discover_action_rules", None)
            if callable(discover) and discover(context_action, cwd, roots, self.session):
                self.needs_replan = True
                result = ToolResult(action.name, False,
                    'Not dispatched: newly discovered project rules must be reviewed before executing. '
                    'Read the project rules in the next request and replan the remaining actions.',
                    'progress_required', {'skipped': True})
                self._attach_action_metadata(result, action)
                self._record(result, synthetic=True)
                return True
        return False

    def _may_mutate_workspace(self, risk_level: str) -> bool:
        return risk_level in {"write", "execute", "test", "destructive"}

    def _delegated_scope_problem(self, action, definition, request: UserRequest) -> ToolResult | None:
        if getattr(self.environment.tools,"internal_notebook_for",lambda name:None)(action.name) is not None:
            return None
        contract = request.metadata.get("delegated_task")
        if not isinstance(contract, dict) or definition is None:
            return None
        resources = contract.get("allowed_resources", ["."])
        if not isinstance(resources, list) or "." in resources:
            return None
        candidates: list[str] = []
        for key in ("path", "cwd"):
            value = action.arguments.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)
        if action.name == "patch":
            diff = action.arguments.get("diff")
            if isinstance(diff, str):
                for line in diff.splitlines():
                    if line.startswith(("+++ b/", "--- a/")):
                        candidates.append(line[6:].strip())
        if not candidates and action.name in self.environment.non_resource_control_tools:
            return None
        if not candidates:
            return ToolResult(
                action.name,
                False,
                "delegated action does not identify a resource covered by its task contract",
                "delegated_resource_not_allowed",
            )

        root = Path(request.cwd).resolve()
        allowed_roots = [(root / str(value)).resolve() for value in resources if isinstance(value, str)]
        for candidate in candidates:
            resolved = Path(candidate)
            if not resolved.is_absolute():
                resolved = root / resolved
            resolved = resolved.resolve()
            if not any(resolved == allowed or resolved.is_relative_to(allowed) for allowed in allowed_roots):
                return ToolResult(
                    action.name,
                    False,
                    f"resource is outside the delegated task contract: {candidate}",
                    "delegated_resource_not_allowed",
                    metadata={"resource": candidate, "allowed_resources": list(resources)},
                )
        return None

    def _delegated_effect_problem(self, definition, request: UserRequest) -> ToolResult | None:
        contract = request.metadata.get("delegated_task")
        if definition is None or not isinstance(contract, dict):
            return None
        effects = contract.get("allowed_effects")
        if not isinstance(effects, list):
            return ToolResult(
                definition.name,
                False,
                "delegated task contract is missing a valid allowed_effects list",
                "delegated_contract_invalid",
            )
        if definition.risk_level in effects:
            return None
        return ToolResult(
            definition.name,
            False,
            f"delegated task does not allow {definition.risk_level} effects",
            "delegated_effect_not_allowed",
            metadata={"requested_effect": definition.risk_level},
        )

    def _approval_remembered(self, approval_key: tuple[str, str, str], approved_actions: set[tuple[str, str, str]]) -> bool:
        return approval_key[1] != "destructive" and approval_key in approved_actions

    def _approval_decision(self, action, reason: str, scope: str = "workspace_path") -> bool | None:
        handler = self.environment.execution_context.interaction_handler
        if handler is not None:
            return handler("approval", action, reason,
                           self._task_workspace_root(self.request, self.session), scope)
        if self.environment.approval_callback is None:
            return None
        started = time.monotonic()
        try:
            approved = self.environment.approval_callback(action, reason)
        finally:
            waited = max(0.0, time.monotonic() - started)
            self.state.approval_wait_seconds += waited
            self.environment.execution_context.approval_wait_seconds = self.state.approval_wait_seconds
        self.environment.logger.record(
            "safety.approval",
            {"tool": action.name, "approved": approved, "reason": reason, "wait_seconds": waited},
        )
        return bool(approved)

    def _execute_action(
        self,
        action,
        cwd: str,
        permissions: PermissionContext,
        session: SessionContext,
        risk_level: str,
    ) -> Generator[ToolCall, ToolExecution, tuple[ToolResult, str | None, ExecutionPhase]]:
        progress_handle = None
        result = None
        action_id = None
        if self.environment.progress_reporter:
            progress_handle = self.environment.progress_reporter.tool_started(action.name)
        try:
            self.environment.raise_if_cancelled()
            journal = self.environment.execution_context.action_journal
            internal_notebook = getattr(self.environment.tools,"internal_notebook_for",lambda name:None)(action.name) is not None
            if internal_notebook:
                journal = None  # Private commits have their own durable receipts.
            if journal is not None:
                action_id = journal.start(action, cwd, risk_level)
            if action_id is not None:
                self.environment.logger.record("action.admitted", {
                    "action_id": action_id, "name": action.name,
                    "workspace": cwd, "risk_level": risk_level,
                    "arguments": action.arguments,
                })
            execution = yield ToolCall(
                action, cwd, permissions.workspace_roots(scopes={"run", "session"}),
                parallel_allowed=risk_level == "read" and not internal_notebook,
                count_action=not internal_notebook,
            )
            result, phase = execution.result, execution.phase
            self._attach_action_metadata(result, action)
            can_retry_with_grant = risk_level == "read" or phase is ExecutionPhase.NOT_STARTED
            if result.error_code == "path_outside_workspace" and can_retry_with_grant:
                if progress_handle is not None:
                    self.environment.progress_reporter.tool_finished(progress_handle, action, result)
                    progress_handle = None

                grant_path = self._workspace_grant_path(result)
                if grant_path is not None:
                    scope = "session"
                    approval = ToolAction(
                        name="workspace_access",
                        arguments={
                            "path": grant_path,
                            "scope": scope,
                            "requested_by": action.name,
                            "original_arguments": dict(action.arguments),
                        },
                    )
                    reason = (
                        f"tool '{action.name}' requested access outside the current workspace: {grant_path}. "
                        "Approve only if this path is part of the task."
                    )
                    if journal is not None and action_id is not None:
                        journal.finish(action_id, result, known_not_started=True)
                        action_id = None
                    approval_decision = self._approval_decision(approval, reason)
                    if approval_decision is not True:
                        ret_res = ToolResult(
                            name=action.name,
                            success=False,
                            output=(
                                "Access outside the workspace was declined by the user."
                                if approval_decision is False
                                else reason
                            ),
                            error_code=(
                                "approval_denied" if approval_decision is False else "approval_required"
                            ),
                            metadata={
                                "action_arguments": dict(action.arguments),
                                "path": grant_path,
                                "requested_by": action.name,
                            },
                        )
                        return ret_res, action_id, phase

                    grant = permissions.grant_workspace_path(grant_path, scope=scope)
                    self._record_workspace_grant(session, grant.path)
                    self.environment.logger.record(
                        "workspace.grant",
                        {"path": grant.path, "scope": grant.scope, "requested_by": action.name},
                    )
                    if self.environment.progress_reporter:
                        progress_handle = self.environment.progress_reporter.tool_started(action.name)
                    self.environment.raise_if_cancelled()
                    retry = yield ToolCall(
                        action, cwd, permissions.workspace_roots(scopes={"run", "session"}),
                        count_action=False,
                    )
                    retried, phase = retry.result, retry.phase
                    self._attach_action_metadata(retried, action)
                    retried.metadata["workspace_grant"] = grant.path
                    retried.metadata["workspace_grant_scope"] = grant.scope
                    retried.metadata["workspace_grant_source"] = "orchestration"
                    result = retried
            if result is not None and result.success and action.name == "workspace_open":
                self._activate_workspace(session, result)
            if self.environment.capability_warehouse is not None and result is not None:
                self.environment.capability_warehouse.mark_used(
                    action.name,
                    success=result.success,
                    error_code=result.error_code,
                )
            return result, action_id, phase
        except WaitRequested:
            progress_handle = None
            raise
        finally:
            if progress_handle is not None:
                if result is None:
                    self.environment.progress_reporter.tool_aborted(progress_handle)
                else:
                    self.environment.progress_reporter.tool_finished(progress_handle, action, result)

    def _call_tool(self, action, *, cwd, allowed_roots) -> ToolExecution:
        tools = self.environment.tools
        execute_tracked = getattr(tools, "execute_tracked", None)
        if callable(execute_tracked):
            return execute_tracked(action, cwd=cwd, allowed_roots=allowed_roots)
        return ToolExecution(tools.execute(action, cwd=cwd, allowed_roots=allowed_roots))

    def _workspace_grant_path(self, result: ToolResult) -> str | None:
        raw_path = result.metadata.get("resolved_path") or result.metadata.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return None
        return str(Path(raw_path).expanduser().resolve(strict=False))

    @staticmethod
    def _activate_workspace(session: SessionContext, result: ToolResult) -> None:
        raw_path = result.metadata.get("path")
        if not isinstance(raw_path, str) or not raw_path:
            return
        candidate = Path(raw_path).expanduser().resolve(strict=False)
        if candidate.is_dir():
            session.workspace_state.active_root = str(candidate)
            session.checkpoint.workspace_root = str(candidate)

    @staticmethod
    def _task_workspace_root(request: UserRequest, session: SessionContext) -> str:
        return session.workspace_state.active_root or request.cwd

    @staticmethod
    def _record_workspace_grant(session: SessionContext, path: str) -> None:
        candidate = str(Path(path).expanduser().resolve(strict=False))
        if candidate not in session.workspace_state.approved_roots:
            session.workspace_state.approved_roots.append(candidate)

    def _action_key(self, action) -> str:
        return json.dumps(
            {"name": action.name, "arguments": action.arguments},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )

    @staticmethod
    def _attach_action_metadata(result: ToolResult, action) -> None:
        if result.error_code == "blocked_by_security_policy":
            return
        result.metadata.setdefault("action_arguments", dict(action.arguments))

    def _duplicate_result(self, action, previous: ToolResult, count: int) -> ToolResult:
        # Read cache reuse is not a repeated side effect. The whole-turn
        # observation policy owns read stagnation, including mixed tool turns.
        read_reuse = previous.success and previous.metadata.get("execution_risk") == "read"
        blocked = not previous.success or (not read_reuse and count > self.environment.max_duplicate_skips)
        return ToolResult(
            name=action.name,
            success=not blocked,
            output=(
                "duplicate tool call skipped because the same action already ran. "
                f"Use the previous result instead of retrying it: {previous.output}"
            ),
            error_code="duplicate_tool_call" if blocked else None,
            metadata={
                **{key: previous.metadata[key] for key in (
                    "execution_workspace", "execution_risk", "path", "start_line", "end_line",
                    "_observation", "_observation_body_complete",
                ) if key in previous.metadata},
                "duplicate": True,
                "duplicate_count": count,
                "duplicate_limit": self.environment.max_duplicate_skips,
                "skipped": True,
                "action_arguments": dict(action.arguments),
                "previous_output": previous.output,
            },
        )
