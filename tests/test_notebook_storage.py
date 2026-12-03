import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from saiworks.notebook import (NotebookStore, NotebookLimits, NotebookError,
    NotebookConflict, NotebookQuotaExceeded, NotebookCommitUncertain, NotebookBusy)

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Storage prototype requires POSIX file locking')


@pytest.fixture
def book(tmp_path):
    return NotebookStore(tmp_path/'private').create(owner_id='owner',task_id='task')


def apply(book, operations, revision=0, identity='operation-one'):
    return book.apply(operations,expected_revision=revision,operation_id=identity)


def create(identity='facts', body='value = 42 kN'):
    return {'op':'create','id':identity,'body':body}


def test_create_read_search_replace_delete_and_pin_are_all_optional(book):
    receipt=apply(book,[create(),{'op':'pin','id':'facts'}])
    assert receipt['revision']==1
    assert book.read('facts')['note']['body']=='value = 42 kN'
    assert book.index()['entries'][0]['pinned']
    assert book.search('42')['matches'][0]['id']=='facts'
    apply(book,[{'op':'replace','id':'facts','body':'corrected = 43 kN'},
                {'op':'unpin','id':'facts'}],1,'correction')
    assert not book.search('42')['matches']
    assert book.read('facts')['note']['body']=='corrected = 43 kN'
    apply(book,[{'op':'delete','id':'facts'}],2,'deletion')
    assert book.index()['total']==0
    assert not book.search('43')['matches']
    with pytest.raises(NotebookError):book.read('facts')


@pytest.mark.parametrize('body', ['# Notes\n```python\nx=1\n```', '$F=ma$',
    '|a|b|\n|1|2|', 'graph LR\n A-->B', '{"arbitrary":"structure"}', '中文草稿'])
def test_body_is_free_text_and_never_executed(book,body):
    apply(book,[create(body=body)])
    assert book.read('facts')['note']['body']==body


def test_unused_notebook_and_read_only_access_do_not_advance_revision(book):
    assert book.index()['revision']==0
    assert book.search('anything')['revision']==0
    assert book.snapshot()['receipts']=={}


def test_relative_storage_root_does_not_follow_later_process_cwd(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    notebook=NotebookStore('private').create(owner_id='owner',task_id='task')
    apply(notebook,[create()])
    other=tmp_path/'other';other.mkdir()
    monkeypatch.chdir(other)
    assert notebook.read('facts')['note']['body']=='value = 42 kN'
    assert not (other/'private').exists()


def test_batch_failure_rolls_back_all_changes(book):
    with pytest.raises(NotebookError):
        apply(book,[create(),{'op':'delete','id':'missing'}])
    assert book.snapshot()['revision']==0
    assert book.index()['total']==0
    with pytest.raises(NotebookError):
        apply(book,[create(body=123),{'op':'delete','id':'facts'}])
    assert book.snapshot()['revision']==0


def test_exact_retry_returns_original_receipt_but_conflicting_id_is_rejected(book):
    receipt=apply(book,[create()])
    apply(book,[create('second')],1,'second-operation')
    assert apply(book,[create()])==receipt
    assert book.snapshot()['revision']==2
    with pytest.raises(NotebookConflict):apply(book,[create(body='different')])
    with pytest.raises(NotebookConflict):apply(book,[create('third')],0,'new-operation')


def test_delete_recreate_delete_is_not_suppressed_as_duplicate_action(book):
    apply(book,[create()])
    apply(book,[{'op':'delete','id':'facts'}],1,'delete-first')
    apply(book,[create(body='replacement')],2,'recreate')
    apply(book,[{'op':'delete','id':'facts'}],3,'delete-second')
    assert book.index()['total']==0
    assert book.snapshot()['revision']==4


def test_reopen_checks_owner_and_task_before_returning_handle(book):
    apply(book,[create()])
    reopened=NotebookStore(book.store.root).open(book.scope,owner_id='owner',task_id='task')
    assert reopened.read('facts')['note']['body']=='value = 42 kN'
    for owner,task in [('other','task'),('owner','different-task')]:
        with pytest.raises(NotebookError):book.store.open(book.scope,owner_id=owner,task_id=task)
    other=book.store.create(owner_id='owner',task_id='different-task')
    assert not other.index()['entries']
    with pytest.raises(NotebookError):book.store.open('../escape',owner_id='owner',task_id='task')


def test_concurrent_handles_compare_revision_under_same_lock(book):
    second=book.store.open(book.scope,owner_id='owner',task_id='task')
    def update(handle,identity):
        try:return apply(handle,[create(identity)],0,identity)['revision']
        except NotebookConflict:return 'conflict'
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda pair:update(*pair),[(book,'first'),(second,'second')]))
    assert sorted(results,key=str)==[1,'conflict']
    assert book.index()['total']==1


@pytest.mark.parametrize('limits,operations', [
    (NotebookLimits(max_note_bytes=2),[create(body='中文')]),
    (NotebookLimits(max_pinned_chars=2),[create(),{'op':'pin','id':'facts'}]),
    (NotebookLimits(max_active_bytes=3),[create(body='abcd')]),
    (NotebookLimits(max_notes=1),[create(),create('second')]),
    (NotebookLimits(max_batch_operations=1),[create(),create('second')]),
    (NotebookLimits(max_batch_bytes=10),[create()]),
])
def test_resource_limits_are_atomic_upper_bounds(tmp_path,limits,operations):
    notebook=NotebookStore(tmp_path/'private',limits).create(owner_id='owner',task_id='task')
    with pytest.raises(NotebookQuotaExceeded):apply(notebook,operations)
    assert notebook.index()['revision']==0


def test_commit_budget_bounds_receipts_without_forgetting_retry_identity(tmp_path):
    notebook=NotebookStore(tmp_path/'private',NotebookLimits(max_commits=1)).create(owner_id='o',task_id='t')
    receipt=apply(notebook,[create()])
    assert apply(notebook,[create()])==receipt
    with pytest.raises(NotebookQuotaExceeded):apply(notebook,[{'op':'delete','id':'facts'}],1,'new')
    assert notebook.snapshot()['revision']==1


def test_failed_replacement_preserves_previous_state_and_cleans_temporary_file(book):
    with patch('saiworks.notebook.os.replace',side_effect=OSError('fixture')):
        with pytest.raises(OSError):apply(book,[create()])
    assert book.snapshot()['revision']==0
    assert not list(book.store.root.glob('*.tmp'))


def test_post_replacement_sync_failure_is_uncertain_and_retry_recovers_receipt(book):
    real_fsync=os.fsync;calls=[]
    def fail_directory(fd):
        calls.append(fd)
        if len(calls)==2:raise OSError('fixture')
        real_fsync(fd)
    with patch('saiworks.notebook.os.fsync',side_effect=fail_directory):
        with pytest.raises(NotebookCommitUncertain) as raised:apply(book,[create()])
    assert raised.value.scope==book.scope
    assert book.snapshot()['revision']==1
    assert apply(book,[create()])['revision']==1


def test_corrupt_snapshot_is_not_silently_reset(book):
    book.path.write_text('{broken')
    with pytest.raises(NotebookError):book.snapshot()
    assert book.path.read_text()=='{broken'


def test_symlink_snapshot_and_lock_are_not_followed(book,tmp_path):
    outside=tmp_path/'outside';outside.write_text('do not overwrite')
    book.path.unlink();book.path.symlink_to(outside)
    with pytest.raises(OSError):book.snapshot()
    assert outside.read_text()=='do not overwrite'
    lock=book.path.with_suffix('.lock');lock.unlink();lock.symlink_to(outside)
    with pytest.raises(OSError):book.snapshot()
    assert outside.read_text()=='do not overwrite'


def test_index_and_reads_are_bounded_and_do_not_alias_persistent_state(book):
    apply(book,[create('a',body='abcdef'),create('b'),create('c')])
    index=book.index(limit=1)
    assert index['next_offset']==1 and len(index['entries'])==1
    read=book.read('a',offset=2,max_chars=2)
    assert read['note']['body']=='cd' and read['next_offset']==4
    read['note']['body']='mutated caller copy'
    assert book.read('a')['note']['body']=='abcdef'
    assert book.path.stat().st_mode & 0o777==0o600


def test_committed_state_survives_abrupt_child_exit(book):
    source='\n'.join([
        'import os',
        'from saiworks.notebook import NotebookStore',
        f'b=NotebookStore({str(book.store.root)!r}).open({book.scope!r},owner_id="owner",task_id="task")',
        'b.apply([{"op":"create","id":"child","body":"saved before exit"}],expected_revision=0,operation_id="child-operation")',
        'os._exit(0)',
    ])
    env=dict(os.environ,PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'))
    result=subprocess.run([sys.executable,'-c',source],env=env,timeout=5,capture_output=True)
    assert result.returncode==0,result.stderr.decode()
    assert book.read('child')['note']['body']=='saved before exit'


def test_separate_processes_do_not_overwrite_the_same_expected_revision(book):
    source='\n'.join([
        'from saiworks.notebook import NotebookStore,NotebookConflict',
        'import sys',
        f'b=NotebookStore({str(book.store.root)!r}).open({book.scope!r},owner_id="owner",task_id="task")',
        'try:',
        ' b.apply([{"op":"create","id":sys.argv[1],"body":"saved"}],expected_revision=0,operation_id=sys.argv[1])',
        ' print("committed")',
        'except NotebookConflict: print("conflict")',
    ])
    env=dict(os.environ,PYTHONPATH=str(Path(__file__).resolve().parents[1]/'src'))
    processes=[subprocess.Popen([sys.executable,'-c',source,identity],env=env,
        stdout=subprocess.PIPE,stderr=subprocess.PIPE) for identity in ('first','second')]
    try:
        results=[p.communicate(timeout=5) for p in processes]
        assert all(p.returncode==0 for p in processes),results
        assert sorted(out.decode().strip() for out,_ in results)==['committed','conflict']
        assert book.snapshot()['revision']==1
    finally:
        for process in processes:
            if process.poll() is None:process.kill();process.communicate()


def test_lock_contention_has_deadline_and_cancellation(book,monkeypatch):
    import threading
    from saiworks import notebook as module
    with patch.object(module.fcntl,'flock',side_effect=BlockingIOError), \
            patch.object(module.time,'monotonic',side_effect=[0,10]):
        with pytest.raises(NotebookBusy):book.snapshot()
    cancellation=threading.Event();cancellation.set();book.store.cancellation=cancellation
    with pytest.raises(KeyboardInterrupt):book.snapshot()
