"""Trusted task-private control tools, independent from Notebook semantics."""
import json
from .base import SimpleTool
from ..notebook import NotebookError,NotebookConflict,NotebookQuotaExceeded,NotebookCommitUncertain,NotebookBusy
from ..resources import ResourceExhausted
from ..types import ToolResult

class PrivateRuntimeTool(SimpleTool):
    """The executor checks this class, not a model/MCP-supplied name or flag."""
    def __init__(self, binding, name, description, properties, required):
        self.binding = binding
        def handler(action, context):
            try:
                value = binding.call(name, action.arguments)
                output = json.dumps(value, ensure_ascii=False)
                if len(output.encode()) > context.max_output_bytes:
                    raise NotebookQuotaExceeded("Notebook response exceeds tool budget; request fewer entries")
                return ToolResult(name, True, output)
            except NotebookCommitUncertain:
                message=("Task state commit uncertain; read current task_state and compare before another update."
                         if name=='task_state' else "Commit result uncertain; retry the same operation_id and arguments or inspect the current revision.")
                return ToolResult(name, False, message,"notebook_commit_uncertain")
            except NotebookConflict:
                return ToolResult(name, False, "Notebook changed or operation identity conflicts; inspect current revision before a new operation.",
                                  "notebook_conflict")
            except ResourceExhausted as error:
                return ToolResult(name, False, str(error), "notebook_quota_exceeded")
            except NotebookQuotaExceeded as error:
                return ToolResult(name, False, str(error), "notebook_quota_exceeded")
            except NotebookBusy as error:
                return ToolResult(name, False, str(error), "tool_failed")
            except NotebookError as error:
                return ToolResult(name, False, str(error), "invalid_argument_value")
            except OSError:
                return ToolResult(name, False, "Task-private runtime storage unavailable; no external operation was performed.", "tool_failed")
        super().__init__(name, description, {}, handler,
            input_schema={"type":"object", "properties":properties, "required":list(required), "additionalProperties":False},
            risk_level="read")
