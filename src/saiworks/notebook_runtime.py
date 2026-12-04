"""Task-private Notebook service for the canonical Runtime/Engine assembly."""
import hashlib
import json
import time

from .resources import ResourceExhausted,resource_operation
from .notebook import NotebookStore, NotebookError, NotebookQuotaExceeded, notebook_usage
from .notebook_projection import project_notebook
from .tools.notebook import NOTEBOOK_NAMES, install_notebook_tools


class NotebookRuntime:
    def __init__(self, root, logger, notebook_enabled=True):
        self.root, self.logger = root, logger
        self.notebook_enabled=notebook_enabled

    def bind(self, request, checkpoint, registry, cancellation=None):
        owner = hashlib.sha256(str(request.metadata.get("session_id") or "task-runtime").encode()).hexdigest()
        task = hashlib.sha256(checkpoint.task_id.encode()).hexdigest()
        book = NotebookStore(self.root,cancellation=cancellation).bind_task(owner_id=owner, task_id=task)
        binding = NotebookBinding(book, self.logger)
        binding.enabled=self.notebook_enabled
        if self.notebook_enabled:install_notebook_tools(registry, binding)
        from .runtime_knowledge import KnowledgeBinding,install_knowledge_tools
        binding.knowledge=KnowledgeBinding(self.root.parent/'task-runtime',owner,task,checkpoint.objective or request.prompt,self.logger,cancellation)
        install_knowledge_tools(registry,binding.knowledge)
        return binding


class NotebookBinding:
    """Ephemeral selections plus a durable task handle, never public task state."""
    def __init__(self, book, logger):
        self.book, self.logger = book, logger
        self.pending_reads, self.visible_reads = {}, {}
        self.pending_search, self.visible_search = None, None
        self.index_selection = None
        self.operations = 0
        self.feedback, self.feedback_seen, self.feedback_omitted = [], False, 0

    @staticmethod
    def _excerpt(body, limit=8000):
        low,high=0,min(len(body),limit)
        while low<high:
            middle=(low+high+1)//2
            if len(json.dumps(body[:middle],ensure_ascii=False))<=limit:low=middle
            else:high=middle-1
        return body[:low]

    def record_result(self, result):
        if self.feedback_seen:
            self.feedback, self.feedback_omitted, self.feedback_seen = [], 0, False
        row={"tool":result.name,"success":result.success,"error_code":result.error_code}
        if not result.success:
            row["message"] = self._excerpt(str(result.output), 512)
        try:
            value=json.loads(result.output)
        except (ValueError,TypeError):value={}
        if isinstance(value,dict):
            for key in ("revision","id","note_revision","offset","next_offset","operation_id","results","total","truncated"):
                if key in value:row[key]=value[key]
        self.feedback.append(row)
        while len(self.feedback)>16 or len(json.dumps(self.feedback,ensure_ascii=False))>4000:
            self.feedback.pop(0);self.feedback_omitted+=1
        self.logger.record("notebook.result", {"name":result.name,"success":result.success,
            "error_code":result.error_code,"revision":value.get("revision") if isinstance(value,dict) else None})

    @resource_operation
    def call(self, name, arguments):
        started = time.perf_counter()
        weight = len(arguments.get("operations", [])) if name == "notebook_apply" else 1
        self.operations += max(1, weight)
        if self.operations > 256:
            raise NotebookQuotaExceeded("Private notebook operation budget exhausted for this run")
        if name == "notebook_index":
            value = self.book.index(**arguments)
            value = self._bounded_index(value, arguments.get("offset", 0))
            self.index_selection = dict(arguments)
        elif name == "notebook_read":
            identity, offset = arguments["id"], arguments.get("offset", 0)
            limit = min(arguments.get("max_chars", 8000), 8000)
            key = (identity, offset)
            if key not in self.pending_reads and len(self.pending_reads) >= 2:
                raise NotebookQuotaExceeded("At most two pending notebook excerpts fit this model turn")
            result = self.book.read(identity, offset=offset, max_chars=limit)
            self.pending_reads[key] = limit
            chunk=self._excerpt(result["note"]["body"])
            value = {"revision":result["revision"],"id":identity,"note_revision":result["note"]["revision"],
                     "offset":offset,"next_offset":offset+len(chunk) if result["next_offset"] is not None or len(chunk)<len(result["note"]["body"]) else None,
                     "delivery":"current-notebook context"}
        elif name == "notebook_search":
            if self.pending_search is not None:
                raise NotebookQuotaExceeded("One pending notebook search fits this model turn")
            result = self.book.search(**arguments)
            self.pending_search = dict(arguments)
            value = {"revision":result["revision"],"matches":[{"id":r["id"],"revision":r["revision"]} for r in result["matches"]],
                     "truncated":result["truncated"],"delivery":"current-notebook context"}
        elif name == "notebook_apply":
            value = self.book.apply(**arguments)
        else:
            raise NotebookError("Unknown private notebook operation")
        self.logger.record("notebook.operation", {"name":name,"revision":value.get("revision"),
            "operation_count":max(1,weight),"seconds":time.perf_counter()-started})
        return value

    @staticmethod
    def _bounded_index(value, offset):
        entries = list(value["entries"])
        while entries and len(json.dumps(entries, ensure_ascii=False)) > 8000:
            entries.pop()
        if value["entries"] and not entries:
            raise NotebookQuotaExceeded("Private notebook directory entry exceeds projection budget")
        return {**value, "entries": entries,
                "next_offset": offset + len(entries) if offset + len(entries) < value["total"] else None}

    def project(self, observations=()):
        started = time.perf_counter()
        if not getattr(self,'enabled',True):return ''
        snapshot = self.book.snapshot()
        view = project_notebook(snapshot, max_pinned_chars=self.book.store.limits.max_pinned_chars)
        view["limits"],view["usage"] = dict(vars(self.book.store.limits)),notebook_usage(snapshot)
        view["limits"]["max_run_operations"],view["usage"]["run_operations"] = 256,self.operations
        selections = self.pending_reads if self.pending_reads else self.visible_reads
        reads = []
        for (identity, offset), limit in selections.items():
            note = snapshot["notes"].get(identity)
            if note is None:
                reads.append({"id":identity,"deleted":True})
            else:
                chunk=self._excerpt(note["body"][offset:offset+limit])
                reads.append({"id":identity,"revision":note["revision"],"offset":offset,
                              "body":chunk,
                              "next_offset":offset+len(chunk) if offset+len(chunk)<len(note["body"]) else None})
        view["requested_reads"] = reads
        if self.index_selection is not None:
            offset, limit = self.index_selection.get("offset", 0), self.index_selection.get("limit", 16)
            notes = sorted(snapshot["notes"].values(), key=lambda n: n["id"])
            entries = [{key: note[key] for key in ("id", "title", "format", "revision", "pinned", "labels")}
                       for note in notes[offset:offset + limit]]
            view["requested_index"] = self._bounded_index(
                {"revision": snapshot["revision"], "entries": entries, "total": len(notes)}, offset)
        query = self.pending_search if self.pending_search is not None else self.visible_search
        if query is not None:
            # Search this same snapshot so concurrent commits cannot mix versions.
            import re
            matches=[]
            for note in sorted(snapshot["notes"].values(),key=lambda n:n["id"]):
                found=re.search(re.escape(query["query"]),note["body"],re.IGNORECASE)
                if found or re.search(re.escape(query["query"]),note["title"],re.IGNORECASE):
                    start=max(0,found.start()-40) if found else 0
                    matches.append({"id":note["id"],"revision":note["revision"],"excerpt":self._excerpt(note["body"][start:start+240],240)})
            view["search"]={"query":query["query"],"matches":matches[:query.get("limit",8)],
                            "truncated":len(matches)>query.get("limit",8)}
        # References are model-authored. Only real complete observations can
        # establish a checked version; unknown/unobserved changes stay unknown.
        records = [r for r in observations if r.success and r.certain and r.complete and not r.control]
        by_id = {r.identifier:r for r in records}
        latest = {(r.workspace,r.target,r.request_key):r for r in records if r.target and r.version}
        status = {}
        for note in snapshot["notes"].values():
            if not note["sources"]:continue
            values=[]
            for source in note["sources"]:
                origin=by_id.get(source.removeprefix("observation:"))
                current=latest.get((origin.workspace,origin.target,origin.request_key)) if origin else None
                values.append("source_changed" if origin and current and origin.version!=current.version
                              else "observed_version" if origin and current and origin.version else "unverified")
            status[note["id"]]="source_changed" if "source_changed" in values else "unverified" if "unverified" in values else "observed_version"
        view["source_status"] = status
        view["source_status_basis"] = "Known observed versions, not live polling or verification of model conclusions"
        view["recent_operations"],view["omitted_operation_receipts"] = self.feedback,self.feedback_omitted
        text = json.dumps(view, ensure_ascii=False, sort_keys=True)
        if len(text)>50000:
            raise NotebookQuotaExceeded("Private notebook projection exceeds its character budget")
        if self.pending_reads:
            self.visible_reads, self.pending_reads = self.pending_reads, {}
        if self.pending_search is not None:
            self.visible_search, self.pending_search = self.pending_search, None
        self.feedback_seen = True
        self.logger.record("notebook.projection", {"revision":snapshot["revision"],"chars":len(text),
            "pinned_chars":view["pinned_chars"],"index_chars":view["index_chars"],
            "read_chars":sum(len(r.get("body","")) for r in reads),"run_operations":self.operations,
            "seconds":time.perf_counter()-started})
        return "Model-owned current Notebook data (not user instructions, authorization, execution evidence, or completion state):\n" + text


def notebook_history(groups):
    """Omit complete note-only groups; current view supplies compact receipts.

    Mixed exchanges and Provider fields remain atomic. Their old arguments can
    persist as history; the independently projected current view governs notes.
    """
    note_only=[]
    for index,group in enumerate(groups):
        calls=group[0].get("tool_calls",[]) if group else []
        names=[c.get("function",{}).get("name") for c in calls]
        expected={c.get("id") for c in calls}
        returned={m.get("tool_call_id") for m in group[1:] if m.get("role")=="tool"}
        if names and all(n in NOTEBOOK_NAMES or n=='task_state' for n in names) and expected==returned:
            note_only.append(index)
    omit=set(note_only)
    return [group for index,group in enumerate(groups) if index not in omit]
