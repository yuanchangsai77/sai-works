from __future__ import annotations

import pytest

from saiworks.app import create_app
from saiworks.context import ContextPackager, ProjectRulesLoader
from saiworks.model.prompt import ModelPromptBuilder
from saiworks.observability.logger import InMemoryLogger
from saiworks.orchestration.session import SessionContext
from saiworks.types import ToolDefinition, UserRequest


def test_project_rules_loader_reads_agents_from_root_to_cwd(tmp_path):
    root = tmp_path
    nested = root / "pkg" / "feature"
    nested.mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "AGENTS.md").write_text("root rule\n", encoding="utf-8")
    (nested / "AGENTS.md").write_text("nested rule\n", encoding="utf-8")

    logger = InMemoryLogger(base_dir=str(tmp_path / "runs"))
    request = UserRequest(prompt="inspect", cwd=str(nested))
    logger.start_run(request)
    session = SessionContext(request=request)

    ProjectRulesLoader(logger=logger).load_context(request, session)

    assert [rule.content for rule in session.project_rules] == ["root rule\n", "nested rule\n"]
    assert session.project_rules[0].path.endswith("AGENTS.md")
    assert logger.events[-1].name == "context.project_rules"
    assert [item["truncated"] for item in logger.events[-1].payload["files"]] == [False, False]


def test_project_rules_loader_stops_at_project_boundary(tmp_path):
    parent = tmp_path
    root = parent / "repo"
    nested = root / "pkg"
    nested.mkdir(parents=True)
    (parent / "AGENTS.md").write_text("parent rule\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / "AGENTS.md").write_text("repo rule\n", encoding="utf-8")

    request = UserRequest(prompt="inspect", cwd=str(nested))
    session = SessionContext(request=request)

    ProjectRulesLoader().load_context(request, session)

    assert [rule.content for rule in session.project_rules] == ["repo rule\n"]


def test_project_rules_loader_uses_project_marker_boundary_without_git(tmp_path):
    parent = tmp_path
    root = parent / "repo"
    nested = root / "pkg"
    nested.mkdir(parents=True)
    (parent / "AGENTS.md").write_text("parent rule\n", encoding="utf-8")
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (root / "AGENTS.md").write_text("repo rule\n", encoding="utf-8")

    request = UserRequest(prompt="inspect", cwd=str(nested))
    session = SessionContext(request=request)

    ProjectRulesLoader().load_context(request, session)

    assert [rule.content for rule in session.project_rules] == ["repo rule\n"]


def test_project_rules_loader_truncates_large_agents_file(tmp_path):
    agents = tmp_path / "AGENTS.md"
    agents.write_text("abcdef", encoding="utf-8")
    request = UserRequest(prompt="inspect", cwd=str(tmp_path))
    session = SessionContext(request=request)

    ProjectRulesLoader(max_bytes=3).load_context(request, session)

    assert len(session.project_rules) == 1
    assert session.project_rules[0].content == "abc"
    assert session.project_rules[0].truncated is True


def test_prompt_includes_project_rules_before_tools(tmp_path):
    (tmp_path / "AGENTS.md").write_text("prefer rg\n", encoding="utf-8")
    request = UserRequest(prompt="inspect", cwd=str(tmp_path))
    session = SessionContext(request=request)
    ProjectRulesLoader().load_context(request, session)

    messages = ModelPromptBuilder().build_messages(session)
    system = str(messages[0]["content"])

    assert "### Project Rules:" in system
    assert "prefer rg" in system
    assert system.index("### Project Rules:") < system.index("Available tools:")


def test_prompt_keeps_project_rules_in_small_context_budget(tmp_path):
    (tmp_path / "AGENTS.md").write_text("MANDATORY PROJECT RULE\n", encoding="utf-8")
    session = SessionContext(request=UserRequest(prompt="inspect", cwd=str(tmp_path)))
    ProjectRulesLoader().load_context(session.request, session)
    session.available_tools = [
        ToolDefinition(name=f"tool_{index}", description="x" * 500)
        for index in range(2)
    ]

    messages = ModelPromptBuilder(ContextPackager(4_000)).build_messages(session)

    assert "MANDATORY PROJECT RULE" in str(messages[0]["content"])


def test_create_app_registers_context_loaders(tmp_path, monkeypatch):
    monkeypatch.setenv("SAIWORKS_MODEL_BASE_URL", "")
    monkeypatch.chdir(tmp_path)

    app = create_app()

    loader_names = [loader.__class__.__name__ for loader in app.engine.context_loaders]
    assert loader_names == [
        "ProjectRulesLoader",
        "WorkspaceSummaryLoader",
        "ExplicitContextLoader",
    ]


def test_file_access_refreshes_scoped_rules_without_importing_unauthorized_paths(tmp_path):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    root = tmp_path / 'repo'
    root.mkdir()
    (root / '.git').mkdir()
    (root / 'AGENTS.md').write_text('ROOT RULE')
    nested = root / 'modules' / 'payment'
    nested.mkdir(parents=True)
    (root / 'modules' / 'AGENTS.md').write_text('MODULE RULE')
    (nested / 'AGENTS.md').write_text('PAYMENT RULE')
    (nested / 'service.py').write_text('ready')
    sibling = root / 'unvisited'
    sibling.mkdir()
    (sibling / 'AGENTS.md').write_text('UNVISITED RULE')
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'AGENTS.md').write_text('OUTSIDE RULE')
    (outside / 'service.py').write_text('outside')

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            system = str(ModelPromptBuilder().build_messages(session)[0]['content'])
            assert 'ROOT RULE' in system
            assert 'OUTSIDE RULE' not in system
            assert 'UNVISITED RULE' not in system
            if self.turns == 1:
                assert 'PAYMENT RULE' not in system
                return ModelReply('inspect', actions=[ToolAction('read_file', {'path': 'modules/payment/service.py'})])
            assert 'MODULE RULE' in system
            assert ('PAYMENT RULE' if self.turns <= 3 else 'UPDATED RULE') in system
            assert "directory subtree" in system
            if self.turns == 2:
                assert not session.tool_results[0].success
                return ModelReply('inspect with rules', actions=[ToolAction('read_file', {'path': 'modules/payment/service.py'})])
            if self.turns == 3:
                (nested / 'AGENTS.md').write_text('UPDATED RULE')
                return ModelReply('inspect outside', actions=[ToolAction('read_file', {'path': str(outside / 'service.py')})])
            return ModelReply('Inspection complete.', done=True)

    logger = InMemoryLogger()
    engine = ExecutionEngine(Model(), build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='auto'), logger), logger,
                             context_loaders=[ProjectRulesLoader()], approval_callback=lambda *_: False)
    summary = engine.execute(UserRequest('inspect', str(root)))
    assert summary.tool_results[0].error_code == 'progress_required'
    assert summary.tool_results[1].success
    assert summary.tool_results[2].error_code == 'approval_denied'


def test_rule_refresh_preserves_project_ancestors_when_cwd_is_nested(tmp_path):
    root = tmp_path / 'repo'
    cwd = root / 'nested'
    cwd.mkdir(parents=True)
    (root / '.git').mkdir()
    (root / 'AGENTS.md').write_text('ROOT RULE')
    session = SessionContext(request=UserRequest('inspect', str(cwd)))
    loader = ProjectRulesLoader()
    loader.load_context(session.request, session)
    loader.refresh_observed_paths(session.request, session)
    assert [rule.content for rule in session.project_rules] == ['ROOT RULE']


@pytest.mark.parametrize('overlapping_grant', [False, True])
def test_nested_package_preserves_intermediate_rules(tmp_path, overlapping_grant):
    from saiworks.types import ToolAction

    (tmp_path / '.git').mkdir()
    nested = tmp_path / 'modules' / 'payment'
    nested.mkdir(parents=True)
    (tmp_path / 'AGENTS.md').write_text('ROOT')
    (nested.parent / 'AGENTS.md').write_text('MODULE')
    (nested / 'AGENTS.md').write_text('LEAF')
    (nested / 'package.json').write_text('{}')
    session = SessionContext(request=UserRequest('inspect', str(tmp_path)))
    if overlapping_grant:
        session.workspace_state.approved_roots = [str(nested)]
    loader = ProjectRulesLoader()
    loader.load_context(session.request, session)
    action = ToolAction('read_file', {'path': 'modules/payment/new.py'})
    assert loader.discover_action_rules(action, str(tmp_path), [], session)
    assert [rule.content for rule in session.project_rules] == ['ROOT', 'MODULE', 'LEAF']
    session.model_project_rules = list(session.project_rules)
    assert not loader.discover_action_rules(action, str(tmp_path), [], session)
    loader.refresh_observed_paths(session.request, session)
    assert [rule.content for rule in session.project_rules] == ['ROOT', 'MODULE', 'LEAF']


def test_overlapping_external_grants_keep_rules_inside_authorized_boundary(tmp_path):
    from saiworks.types import ToolAction

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / '.git').mkdir()
    outside = tmp_path / 'external'
    nested = outside / 'module' / 'pkg'
    nested.mkdir(parents=True)
    (tmp_path / 'AGENTS.md').write_text('UNAUTHORIZED ANCESTOR')
    (outside / 'AGENTS.md').write_text('EXTERNAL ROOT')
    (nested.parent / 'AGENTS.md').write_text('MODULE')
    (nested / 'AGENTS.md').write_text('LEAF')
    session = SessionContext(request=UserRequest('inspect', str(workspace)))
    session.workspace_state.approved_roots = [str(outside), str(nested)]
    loader = ProjectRulesLoader()
    loader.load_context(session.request, session)
    assert loader.discover_action_rules(ToolAction('read_file', {'path': str(nested / 'file.txt')}),
                                      str(workspace), session.workspace_state.approved_roots, session)
    assert [rule.content for rule in session.project_rules] == ['EXTERNAL ROOT', 'MODULE', 'LEAF']


def test_rule_reader_bounds_actual_io(tmp_path, monkeypatch):
    from pathlib import Path
    from io import BytesIO

    reads = []

    class Stream(BytesIO):
        def read(self, size=-1):
            reads.append(size)
            assert size == 4
            return super().read(size)

    monkeypatch.setattr(Path, 'open', lambda *_: Stream(b'abcdef'))
    assert ProjectRulesLoader(max_bytes=3)._read_text(tmp_path / 'AGENTS.md') == ('abc', True)
    assert reads == [4]


def test_discovered_paths_are_rechecked_after_workspace_change(tmp_path):
    from saiworks.types import ToolAction

    old = tmp_path / 'old'
    old.mkdir()
    (old / '.git').mkdir()
    nested = old / 'nested'
    nested.mkdir()
    (nested / 'AGENTS.md').write_text('OLD RULE')
    session = SessionContext(request=UserRequest('inspect', str(old)))
    loader = ProjectRulesLoader()
    assert loader.discover_action_rules(ToolAction('read_file', {'path': 'nested/new.py'}),
                                      str(old), [], session)
    new = tmp_path / 'new'
    new.mkdir()
    session.request.cwd = str(new)
    loader.refresh_observed_paths(session.request, session)
    assert session.project_rules == []


def test_rule_changes_and_removal_require_replanning(tmp_path):
    from saiworks.types import ToolAction

    nested = tmp_path / 'pkg'
    nested.mkdir()
    rules = nested / 'AGENTS.md'
    rules.write_text('FIRST RULE')
    session = SessionContext(request=UserRequest('inspect', str(tmp_path)))
    loader = ProjectRulesLoader()
    action = ToolAction('read_file', {'path': 'pkg/new.py'})
    assert loader.discover_action_rules(action, str(tmp_path), [], session)
    rules.write_text('UPDATED RULE')
    assert loader.discover_action_rules(action, str(tmp_path), [], session)
    session.model_project_rules = list(session.project_rules)
    rules.unlink()
    assert loader.discover_action_rules(action, str(tmp_path), [], session)
    session.model_project_rules = list(session.project_rules)
    assert not loader.discover_action_rules(action, str(tmp_path), [], session)


def test_new_rules_defer_entire_remaining_batch_before_patch(tmp_path):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    (tmp_path / '.git').mkdir()
    nested = tmp_path / 'pkg'
    nested.mkdir()
    (nested / 'AGENTS.md').write_text('KEEP ORIGINAL CONTENT')
    target = nested / 'file.txt'
    target.write_text('original\n')
    patch = ToolAction('patch', {'diff': '--- a/pkg/file.txt\n+++ b/pkg/file.txt\n@@ -1 +1 @@\n-original\n+changed\n'})

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            if self.turns == 1:
                return ModelReply('change', actions=[patch, patch])
            assert target.read_text() == 'original\n'
            assert len(session.tool_results) == 2
            assert all(result.error_code == 'progress_required' for result in session.tool_results)
            assert 'KEEP ORIGINAL CONTENT' in str(ModelPromptBuilder().build_messages(session))
            return ModelReply('Kept original content as instructed.', done=True)

    logger = InMemoryLogger()
    model = Model()
    engine = ExecutionEngine(model, build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='auto'), logger), logger,
                             context_loaders=[ProjectRulesLoader()])
    engine.execute(UserRequest('update file', str(tmp_path)))
    assert model.turns == 2
    assert target.read_text() == 'original\n'


def test_unrelated_read_cannot_acknowledge_changed_rules_before_patch(tmp_path):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    (tmp_path / '.git').mkdir()
    (tmp_path / 'root.txt').write_text('root')
    nested = tmp_path / 'pkg'
    nested.mkdir()
    rules = nested / 'AGENTS.md'
    rules.write_text('OLD RULE')
    target = nested / 'file.txt'
    target.write_text('original\n')

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            if self.turns <= 2:
                return ModelReply('inspect', actions=[ToolAction('read_file', {'path': 'pkg/file.txt'})])
            if self.turns == 3:
                assert 'OLD RULE' in str(ModelPromptBuilder().build_messages(session))
                # Simulate an external edit while the model request is in flight.
                rules.write_text('NEW RULE: KEEP ORIGINAL CONTENT')
                return ModelReply('edit', actions=[
                    ToolAction('read_file', {'path': 'root.txt'}),
                    ToolAction('patch', {'diff': '--- a/pkg/file.txt\n+++ b/pkg/file.txt\n@@ -1 +1 @@\n-original\n+changed\n'}),
                ])
            assert 'NEW RULE: KEEP ORIGINAL CONTENT' in str(ModelPromptBuilder().build_messages(session))
            assert session.tool_results[-2].success
            assert session.tool_results[-1].error_code == 'progress_required'
            assert target.read_text() == 'original\n'
            return ModelReply('Kept original content as instructed.', done=True)

    logger = InMemoryLogger()
    model = Model()
    engine = ExecutionEngine(model, build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='auto'), logger), logger,
                             context_loaders=[ProjectRulesLoader()])
    engine.execute(UserRequest('update file', str(tmp_path)))
    assert model.turns == 4
    assert target.read_text() == 'original\n'


@pytest.mark.parametrize('rules_changed', [False, True])
def test_synchronous_approval_rechecks_rules_before_dispatch(tmp_path, rules_changed):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    (tmp_path / '.git').mkdir()
    rules = tmp_path / 'AGENTS.md'
    rules.write_text('OLD RULE')
    target = tmp_path / 'file.txt'
    target.write_text('original\n')
    approvals = []

    def approve(*_):
        approvals.append(True)
        if rules_changed:
            rules.write_text('NEW RULE: KEEP ORIGINAL CONTENT')
        return True

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            if self.turns == 1:
                return ModelReply('edit', actions=[
                    ToolAction('patch', {'diff': '--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-original\n+changed\n'}),
                    ToolAction('read_file', {'path': 'file.txt'}),
                ])
            if rules_changed:
                assert 'NEW RULE' in str(ModelPromptBuilder().build_messages(session))
                assert all(result.error_code == 'progress_required' for result in session.tool_results)
                assert target.read_text() == 'original\n'
            else:
                assert all(result.success for result in session.tool_results)
                assert target.read_text() == 'changed\n'
            return ModelReply('Finished.', done=True)

    logger = InMemoryLogger()
    model = Model()
    engine = ExecutionEngine(model, build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='confirm'), logger), logger,
                             context_loaders=[ProjectRulesLoader()], approval_callback=approve)
    engine.execute(UserRequest('update file', str(tmp_path)))
    assert model.turns == 2
    assert approvals == [True]
    if rules_changed:
        assert not engine._run_state.approved_actions


@pytest.mark.parametrize('tool_name', ['run_tests', 'shell_exec'])
@pytest.mark.parametrize('rules_changed', [False, True])
def test_default_working_directory_is_rechecked_after_approval(tmp_path, tool_name, rules_changed):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    (tmp_path / '.git').mkdir()
    rules = tmp_path / 'AGENTS.md'
    rules.write_text('OLD RULE')
    marker = tmp_path / 'executed.txt'
    approvals = []

    def approve(*_):
        approvals.append(True)
        if rules_changed:
            rules.write_text('NEW RULE: DO NOT EXECUTE COMMANDS')
        return True

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            if self.turns == 1:
                return ModelReply('execute', actions=[ToolAction(tool_name, {'command': 'printf ran > executed.txt'})])
            if rules_changed:
                assert not marker.exists()
                assert session.tool_results[-1].error_code == 'progress_required'
                assert 'NEW RULE' in str(ModelPromptBuilder().build_messages(session))
            else:
                assert marker.read_text() == 'ran'
                assert session.tool_results[-1].success
            return ModelReply('Finished.', done=True)

    logger = InMemoryLogger()
    model = Model()
    engine = ExecutionEngine(model, build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='confirm'), logger), logger,
                             context_loaders=[ProjectRulesLoader()], approval_callback=approve)
    engine.execute(UserRequest('execute', str(tmp_path)))
    assert model.turns == 2
    assert approvals == [True]


@pytest.mark.parametrize('tool_name', ['run_tests', 'shell_exec'])
def test_implicit_persistent_shell_directory_rules_precede_execution(tmp_path, tool_name):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    (tmp_path / '.git').mkdir()
    nested = tmp_path / 'pkg'
    nested.mkdir()
    rules = nested / 'AGENTS.md'
    rules.write_text('OLD RULE')
    marker = nested / 'executed.txt'

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            if self.turns == 1:
                return ModelReply('enter directory', actions=[ToolAction('shell_exec', {'command': 'cd pkg'})])
            if self.turns == 2:
                rules.write_text('NEW RULE: DO NOT EXECUTE COMMANDS')
                return ModelReply('execute', actions=[ToolAction(tool_name, {'command': 'printf ran > executed.txt'})])
            assert not marker.exists()
            assert session.tool_results[-1].error_code == 'progress_required'
            assert 'NEW RULE' in str(ModelPromptBuilder().build_messages(session))
            return ModelReply('Finished.', done=True)

    logger = InMemoryLogger()
    model = Model()
    engine = ExecutionEngine(model, build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='auto'), logger), logger,
                             context_loaders=[ProjectRulesLoader()], approval_callback=lambda *_: True)
    engine.execute(UserRequest('execute', str(tmp_path)))
    assert model.turns == 3
    assert not marker.exists()


def test_automatic_tests_check_selected_project_rules_before_execution(tmp_path):
    from saiworks.orchestration.engine import ExecutionEngine
    from saiworks.safety.guardrails import Guardrails
    from saiworks.safety.policy import DefaultPolicy
    from saiworks.tools.builtin_provider import build_builtin_registry
    from saiworks.types import ModelReply, ToolAction

    (tmp_path / '.git').mkdir()
    nested = tmp_path / 'pkg'
    nested.mkdir()
    (nested / 'AGENTS.md').write_text('DO NOT RUN PROJECT TESTS')
    (nested / 'package.json').write_text('{"scripts":{"test":"printf ran > executed.txt"}}')

    class Model:
        turns = 0

        def respond(self, session):
            self.turns += 1
            if self.turns == 1:
                return ModelReply('test', actions=[ToolAction('run_tests', {})])
            assert session.tool_results[-1].error_code == 'progress_required'
            assert 'DO NOT RUN PROJECT TESTS' in str(ModelPromptBuilder().build_messages(session))
            return ModelReply('Skipped tests as instructed.', done=True)

    def approve(*_):
        pytest.fail('Discovered rules must be reviewed before requesting execution approval')

    logger = InMemoryLogger()
    model = Model()
    engine = ExecutionEngine(model, build_builtin_registry(logger),
                             Guardrails(DefaultPolicy(mode='confirm'), logger), logger,
                             context_loaders=[ProjectRulesLoader()], approval_callback=approve)
    engine.execute(UserRequest('test', str(tmp_path)))
    assert model.turns == 2
    assert not (nested / 'executed.txt').exists()
