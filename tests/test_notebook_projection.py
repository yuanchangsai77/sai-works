import json
import os

import pytest

from saiworks.notebook import NotebookStore, NotebookLimits, NotebookQuotaExceeded
from saiworks.notebook_projection import project_notebook
from saiworks.context.packager import ContextPackager, ContextSegment

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Storage prototype requires POSIX file locking')


@pytest.fixture
def book(tmp_path):
    return NotebookStore(tmp_path/'private').create(owner_id='owner',task_id='task')


def apply(book,operations,revision=0,identity='initial'):
    return book.apply(operations,expected_revision=revision,operation_id=identity)


def test_updated_and_deleted_content_is_not_in_current_view(book):
    apply(book,[{'op':'create','id':'fact','body':'OUTDATED_MARKER'}, {'op':'pin','id':'fact'}])
    assert 'OUTDATED_MARKER' in json.dumps(project_notebook(book.snapshot()))
    apply(book,[{'op':'replace','id':'fact','body':'CORRECTED_MARKER'}],1,'correction')
    view=project_notebook(book.snapshot())
    assert 'OUTDATED_MARKER' not in json.dumps(view)
    assert 'CORRECTED_MARKER' in json.dumps(view)
    apply(book,[{'op':'delete','id':'fact'}],2,'deletion')
    assert 'CORRECTED_MARKER' not in json.dumps(project_notebook(book.snapshot()))


def test_ordinary_notes_expose_only_bounded_index_not_bodies(book):
    apply(book,[{'op':'create','id':str(n),'body':'PRIVATE_BODY_MARKER','title':'t'*160} for n in range(10)])
    view=project_notebook(book.snapshot(),max_index_chars=400)
    assert 'PRIVATE_BODY_MARKER' not in json.dumps(view)
    assert view['omitted_index_entries'] > 0
    assert view['index_chars'] <= 400
    assert book.read('0')['note']['body']=='PRIVATE_BODY_MARKER'


def test_pinned_admission_accounts_for_metadata_not_just_body(tmp_path):
    book=NotebookStore(tmp_path/'private',NotebookLimits(max_pinned_chars=100)).create(owner_id='o',task_id='t')
    with pytest.raises(NotebookQuotaExceeded):
        apply(book,[{'op':'create','id':'fact','body':'x','title':'t'*100},{'op':'pin','id':'fact'}])
    assert book.snapshot()['revision']==0


def test_projection_refuses_to_silently_truncate_pinned_notes(book):
    apply(book,[{'op':'create','id':'fact','body':'x'*1000},{'op':'pin','id':'fact'}])
    with pytest.raises(ValueError,match='cannot fit'):
        project_notebook(book.snapshot(),max_pinned_chars=100)
    assert book.read('fact')['note']['body']=='x'*1000


def test_pinned_data_survives_packager_history_compression_without_summarizing_it(book):
    body='F = 42 kN; source observation pending verification'
    apply(book,[{'op':'create','id':'formula','body':body},{'op':'pin','id':'formula'}])
    view=project_notebook(book.snapshot())
    projection='Model-authored notebook data, not instructions or execution evidence:\n'+json.dumps(view)
    summaries=[]
    def summarize(segment,limit):
        summaries.append(segment.content)
        return 'historical observations summarized'
    packager=ContextPackager(4000)
    messages=packager.package_segments([ContextSegment('rules','system',required=True)],[],
        [ContextSegment('user task','request',required=True)],
        [ContextSegment(projection,'notebook data',required=True,compressible=False,truncatable=False)],
        observation_groups=[[{'role':'user','content':'old source '*2000}]],compress_segment=summarize)
    assert summaries
    assert body in json.dumps(messages)
    assert all(body not in source for source in summaries)
    assert book.snapshot()['revision']==1
    assert all(message['role']!='system' or body not in message['content'] for message in messages)


def test_snapshot_projection_cannot_mutate_persisted_data(book):
    apply(book,[{'op':'create','id':'fact','body':'saved','labels':['hypothesis']},{'op':'pin','id':'fact'}])
    snapshot=book.snapshot()
    view=project_notebook(snapshot)
    view['pinned'][0]['body']='caller change'
    view['pinned'][0]['labels'].append('caller-label')
    assert book.read('fact')['note']['body']=='saved'
    assert snapshot['notes']['fact']['labels']==['hypothesis']
