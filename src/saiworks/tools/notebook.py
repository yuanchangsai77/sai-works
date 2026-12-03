"""Runtime-issued private cognition tools; not external workspace writes."""
import json

from .base import SimpleTool
from ..notebook import NotebookError, NotebookConflict, NotebookQuotaExceeded, NotebookCommitUncertain, NotebookBusy
from ..types import ToolResult

NOTEBOOK_NAMES = frozenset({"notebook_index", "notebook_read", "notebook_search", "notebook_apply"})


class NotebookTool(SimpleTool):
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
                return ToolResult(name, False, "Commit result uncertain; retry the same operation_id and arguments or inspect the current revision.",
                                  "notebook_commit_uncertain")
            except NotebookConflict:
                return ToolResult(name, False, "Notebook changed or operation identity conflicts; inspect current revision before a new operation.",
                                  "notebook_conflict")
            except NotebookQuotaExceeded as error:
                return ToolResult(name, False, str(error), "notebook_quota_exceeded")
            except NotebookBusy as error:
                return ToolResult(name, False, str(error), "tool_failed")
            except NotebookError as error:
                return ToolResult(name, False, str(error), "invalid_argument_value")
            except OSError:
                return ToolResult(name, False, "Private notebook storage unavailable; no external operation was performed.", "tool_failed")
        super().__init__(name, description, {}, handler,
            input_schema={"type":"object", "properties":properties, "required":list(required), "additionalProperties":False},
            risk_level="read")


def build_notebook_tools(binding):
    text = lambda maximum:{"type":"string", "maxLength":maximum}
    identity={"type":"string", "pattern":"^[A-Za-z0-9_-]{1,64}$"}
    operation={"type":"object", "properties":{
        "op":{"type":"string", "enum":["create","replace","delete","pin","unpin"]},
        "id":identity, "body":text(32768), "title":text(160), "format":text(64),
        "labels":{"type":"array", "maxItems":8, "items":text(64)},
        "sources":{"type":"array", "maxItems":8, "items":text(256)}},
        "required":["op","id"], "additionalProperties":False}
    return [
        NotebookTool(binding,"notebook_index","List bounded private note metadata and notebook revision; no full bodies.",
            {"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1,"maximum":32}},()),
        NotebookTool(binding,"notebook_read","Read a current private note excerpt. The next current-notebook context carries the body; use next_offset for more.",
            {"id":identity,"offset":{"type":"integer","minimum":0},"max_chars":{"type":"integer","minimum":1,"maximum":32000}},("id",)),
        NotebookTool(binding,"notebook_search","Search current private notes lexically; excerpts appear in the next current-notebook context.",
            {"query":{"type":"string","minLength":1,"maxLength":256},"limit":{"type":"integer","minimum":1,"maximum":16}},("query",)),
        NotebookTool(binding,"notebook_apply","Voluntarily create, replace, delete, pin or unpin concise private notes in one atomic batch. create/replace require body; other operations accept only op/id. Retry uncertain commits with identical identity and arguments.",
            {"expected_revision":{"type":"integer","minimum":0},
             "operation_id":{"type":"string","minLength":1,"maxLength":160},
             "operations":{"type":"array","minItems":1,"maxItems":16,"items":operation}},
            ("expected_revision","operation_id","operations")),
    ]


def install_notebook_tools(registry, binding):
    for name in NOTEBOOK_NAMES:
        existing = registry._tools.get(name)
        if existing is not None:
            if not isinstance(existing, NotebookTool):
                raise RuntimeError("Notebook tool name collides with another provider")
            registry.unregister(name)
    for tool in build_notebook_tools(binding):
        registry.register(tool)
