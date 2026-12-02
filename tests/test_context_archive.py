"""Archive persistence, native result ingestion, and exact UTF-8 readback."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from jsonschema import Draft202012Validator

from dataelf.context.config import resolve
from dataelf.context.offload import persist
from dataelf.context.store import ArchiveError, ArchiveStore
from dataelf.context.tools import execute, schemas
from dataelf.ontology.capabilities import CLI_SKILL_REVIEW
from dataelf.ontology.graph.store import write_json

ROOT = Path(__file__).resolve().parents[1]


def test_public_pi_truncation_and_native_tools(tmp_path):
    temporary=tmp_path/'.pi-tmp';temporary.mkdir(mode=0o700)
    env={**os.environ,'TMPDIR':str(temporary)}
    result=subprocess.run(['node','--experimental-strip-types',str(ROOT/'tests/fixtures/offload_native.ts'),str(tmp_path)],env=env,cwd=tmp_path,capture_output=True,text=True,timeout=45)
    assert result.returncode==0,result.stderr
    event=json.loads((tmp_path/'native-result.json').read_text());event.update(toolName='bash',toolCallId='native-call')
    store=ArchiveStore(tmp_path,'analysis_author');receipt=persist(store,event,'s','native_file')
    assert receipt['handling']=='native_file_persist'
    assert receipt['saved_return_complete'] is True and receipt['original_complete'] is True
    assert store.read(receipt['ref'])['original_complete'] is True
    full=Path(event['details']['fullOutputPath']).read_bytes()
    Path(event['details']['fullOutputPath']).unlink()
    assert store.bytes(receipt['ref'])[1]==full
    assert len(list((store.root/'objects').iterdir()))==1
    assert persist(store,event,'s','native_file')['ref']==receipt['ref']
    assert store.db.execute('SELECT count(*) FROM events').fetchone()[0]==1

def test_exact_read_search_errors_and_events(tmp_path):
    store=ArchiveStore(tmp_path,'ontology_author')
    text=json.dumps({'a':0,'flag':False,'null':None,'text':'HEAD'+('甲😀'*2000)+'UNIQUE_MIDDLE'+('甲😀'*2000)+'TAIL'},ensure_ascii=False)
    event={'toolName':'query','toolCallId':'one','content':[{'type':'text','text':text}]}
    first=persist(store,event,'s','custom_text');second=persist(store,{**event,'toolCallId':'two'},'s','custom_text')
    assert first['ref']!=second['ref'] and first['content_hash']==second['content_hash']
    store.close();store=ArchiveStore(tmp_path,'ontology_author');request=first['next_request'];parts=[]
    while request:
        page=store.read(**request['arguments']);parts.append(page['text']);request=page['next_request']
    assert ''.join(parts)==text and 'UNIQUE_MIDDLE' in ''.join(parts)
    result=store.find(tool='query',keyword='UNIQUE_MIDDLE',limit=1)
    assert result['items'][0]['ref']==first['ref'];assert result['next_request']['arguments']['tool']=='query'
    assert store.find(**result['next_request']['arguments'])['items'][0]['ref']==second['ref']
    for code,operation in [
        ('CONTEXT_INVALID_CURSOR',lambda:store.read(first['ref'],cursor='invalid')),
        ('CONTEXT_REF_NOT_FOUND',lambda:store.read('ctx_nonexistent')),
        ('CONTEXT_INVALID_SEQUENCE',lambda:store.find(after_seq=1730000000000)),
        ('CONTEXT_PERMISSION_DENIED',lambda:ArchiveStore(tmp_path,'ontology_reviewer').read(first['ref']))]:
        with pytest.raises(ValueError,match=code):operation()
    (store.root/'objects'/first['content_hash']).write_text('broken')
    with pytest.raises(ValueError,match='CONTEXT_CONTENT_CORRUPT'):store.read(first['ref'])

def test_delete_full_concurrent_crash_reopen(tmp_path):
    env={**os.environ,'PYTHONPATH':str(ROOT)}
    code = '''
import sys
from dataelf.context.store import ArchiveStore
print("ready", flush=True)
sys.stdin.readline()
store = ArchiveStore(sys.argv[1], sys.argv[2])
for i in range(5):
    store.save({"i": i})
store.close()
'''
    jobs = [subprocess.Popen([sys.executable, '-c', code, str(tmp_path), role],
                             env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            for role in ('analysis_author', 'ontology_author')]
    try:
        assert all(job.stdout.readline().strip() == 'ready' for job in jobs)
        for job in jobs:
            job.stdin.write('start\n')
            job.stdin.close()
        assert [job.wait(timeout=90) for job in jobs] == [0, 0]
    finally:
        for job in jobs:
            if job.poll() is None:
                job.kill()
                job.wait()
    crash="from dataelf.context.store import ArchiveStore; import os,sys; s=ArchiveStore(sys.argv[1],'analysis_author'); s.db.execute('BEGIN IMMEDIATE'); s.db.execute('DELETE FROM events'); os._exit(9)"
    assert subprocess.run([sys.executable,'-c',crash,str(tmp_path)],env=env,timeout=45).returncode==9
    store=ArchiveStore(tmp_path,'analysis_author');assert store.db.execute('SELECT count(*) FROM events').fetchone()[0]==10
    assert store.storage['effective_journal_mode']=='delete' and store.db.execute('PRAGMA synchronous').fetchone()[0]==2
    assert len(store.find()['items'])==5;store.close()
    with pytest.raises(ValueError,match='STORAGE_MODE_CONFLICT'):ArchiveStore(tmp_path,'analysis_author',journal_mode='wal')

def test_unsupported_pressure_explicit(monkeypatch):
    monkeypatch.setenv('DATAELF_CONTEXT_OPTIONS','{"pressure_projection_enabled":true}')
    with pytest.raises(ValueError,match='Invalid DATAELF_CONTEXT_OPTIONS'):resolve()
    source=(ROOT/'dataelf/context/runtime.ts').read_text()
    for hook in ["pi.on('context'","pi.on('message_end'","pi.on('session_compact'"]:assert hook not in source


def test_existing_source_receipt_and_role_access(tmp_path):
    from dataelf.domains.ai_index.evidence import EvidenceCatalog
    original=tmp_path/'input.json'
    original.write_text('{"source":"HEAD MIDDLE TAIL","zero":0,"flag":false}')
    record=EvidenceCatalog(tmp_path).import_file(original,role='ontology_author')
    relative=record['response_file'];path=tmp_path/relative;digest=record['response_hash']
    event={'toolName':'ai_index_query','toolCallId':'source','content':[{'type':'text','text':json.dumps({'query':{'response_file':relative,'response_hash':digest},'next_request':{'tool':'ai_index_read','arguments':{'query_id':'q'}}})}]}
    store=ArchiveStore(tmp_path,'ontology_author');receipt=persist(store,event,'s','existing_source')
    assert receipt['saved_return_complete'] is True and 'original_complete' not in receipt
    assert 'original_complete' not in store.read(receipt['ref'])
    with pytest.raises(ValueError,match='CONTEXT_UNSAFE_PATH'):
        persist(store,{**event,'toolName':'unregistered_writer','toolCallId':'spoofed'},'s','existing_source')
    assert not list((store.root/'objects').iterdir())
    reviewer=ArchiveStore(tmp_path,'analysis:formal:hash:reviewer')
    assert reviewer.bytes(receipt['ref'])[1]==path.read_bytes()
    path.write_text('changed')
    with pytest.raises(ValueError,match='CONTEXT_CONTENT_CORRUPT'):reviewer.read(receipt['ref'])


def test_read_error_details_and_initialization_diagnostics(tmp_path):
    store=ArchiveStore(tmp_path,'analysis_author')
    row=store.save('😀xyz'.encode(),raw=True)
    with pytest.raises(ValueError,match='CONTEXT_INVALID_CURSOR'):
        store.read(row['ref'],cursor=f"{row['ref']}:{row['hash']}:1")
    invalid=store.save(b'\xff',raw=True)
    with pytest.raises(ValueError,match='CONTEXT_ENCODING_UNSUPPORTED'):store.read(invalid['ref'])
    from pydantic import ValidationError
    with pytest.raises(ValidationError):execute(store,'context_find',{'after_seq':'1730000000000'})
    store.close()
    blocked=tmp_path/'blocked';blocked.mkdir();(blocked/'.dataelf-context').write_text('blocked')
    task=tmp_path/'task.json';task.write_text(json.dumps({'workspace':str(blocked),'role':'analyst','workflow_policy':'cli_skill_review_v1'}))
    env={**os.environ,'PYTHONPATH':str(ROOT),'OPENAI_API_KEY':'test-secret-do-not-log'}
    result=subprocess.run([sys.executable,'-m','dataelf.context.bridge',str(task)],input='{"op":"setup"}',env=env,cwd=tmp_path,text=True,capture_output=True,timeout=30)
    assert result.returncode!=0
    records=[json.loads(line) for line in (tmp_path/'context_offload.jsonl').read_text().splitlines()]
    assert records[0]['event']=='initialization_failed' and records[0]['error_type']=='FileExistsError'
    assert 'test-secret-do-not-log' not in json.dumps(records)


def test_same_event_cannot_redirect_saved_content(tmp_path):
    store=ArchiveStore(tmp_path,'analysis_author')
    event={'toolName':'query','toolCallId':'c','content':[{'type':'text','text':'first'}]}
    saved=persist(store,event,'session','custom_text')
    with pytest.raises(ValueError,match='CONTEXT_EVENT_CONFLICT'):
        persist(store,{**event,'content':[{'type':'text','text':'changed'}]},'session','custom_text')
    assert store.bytes(saved['ref'])[1]==b'first'
    assert persist(store,event,'new-session','custom_text')['ref']!=saved['ref']


def test_offset_pages_and_legacy_cursors_are_exact(tmp_path):
    with_store=ArchiveStore(tmp_path,'analysis_author')
    text='HEAD 中😀abc\n'*100+'UNIQUE-MIDDLE'+'尾中文😀'*100+'UNIQUE-TAIL'
    row=with_store.save(text.encode(),raw=True,metadata={'fidelity':'original_bytes'})
    args={'ref':row['ref'],'offset_bytes':0,'max_bytes':19};parts=[];pages=[]
    try:
        while args:
            Draft202012Validator(schemas()['context_read']['schema']).validate(args)
            page=execute(with_store,'context_read',args);parts.append(page['text']);pages.append(page)
            if page['next_cursor']:
                old=execute(with_store,'context_read',{'ref':row['ref'],'cursor':page['next_cursor'],'max_bytes':19})
                new=execute(with_store,'context_read',page['next_request']['arguments'])
                assert old==new
                assert 'cursor' not in page['next_request']['arguments']
            args=page['next_request']['arguments'] if page['next_request'] else None
        restored=''.join(parts).encode()
        assert restored==text.encode()
        assert hashlib.sha256(restored).hexdigest()==row['hash']
        assert all(p['end_bytes']<=p['total_bytes'] for p in pages)
        eof=execute(with_store,'context_read',{'ref':row['ref'],'offset_bytes':len(restored)})
        assert eof['eof'] and eof['text']=='' and eof['next_request'] is None
        with pytest.raises(ArchiveError,match='cursor'):
            execute(with_store,'context_read',{'ref':row['ref'],'cursor':row['ref']+':wrong:0'})
    finally:with_store.close()


@pytest.mark.parametrize('offset,match',[(True,'offset_bytes'),(1.5,'offset_bytes'),('1','offset_bytes'),(-1,'offset_bytes'),(100000,'range'),(2,'UTF-8')])
def test_offset_errors_do_not_change_archive(tmp_path,offset,match):
    store=ArchiveStore(tmp_path,'analysis_author');row=store.save(b'A'+ '中'.encode()+b'B',raw=True)
    with pytest.raises(ValueError,match=match):execute(store,'context_read',{'ref':row['ref'],'offset_bytes':offset})
    assert store.bytes(row['ref'])[1]==b'A'+ '中'.encode()+b'B'
    with pytest.raises(ValueError,match='mutually exclusive'):
        execute(store,'context_read',{'ref':row['ref'],'cursor':f"{row['ref']}:{row['hash']}:0",'offset_bytes':0})
    assert store.db.execute('SELECT count(*) FROM events').fetchone()[0]==1
    store.close()


def test_offset_permissions_reference_corruption(tmp_path):
    store=ArchiveStore(tmp_path,'analysis_author');row=store.save(b'private',raw=True)
    reviewer=ArchiveStore(tmp_path,'analysis_reviewer')
    with pytest.raises(ArchiveError) as error:execute(reviewer,'context_read',{'ref':row['ref'],'offset_bytes':0})
    assert error.value.code=='CONTEXT_PERMISSION_DENIED'
    with pytest.raises(ArchiveError) as error:execute(store,'context_read',{'ref':'ctx_missing'})
    assert error.value.code=='CONTEXT_REF_NOT_FOUND'
    (store.root/'objects'/row['hash']).write_bytes(b'damaged')
    with pytest.raises(ArchiveError) as error:execute(store,'context_read',{'ref':row['ref']})
    assert error.value.code=='CONTEXT_CONTENT_CORRUPT'
    reviewer.close();store.close()


def test_read_rejection_is_correlated_not_offload_degradation(tmp_path):
    workspace=tmp_path/'work';workspace.mkdir()
    store=ArchiveStore(workspace,'analysis_author');row=store.save(b'abc',raw=True);store.close()
    from dataelf.discovery.domain_services import bind
    bind(workspace,'ai_index')
    task=tmp_path/'context.json';write_json(task,{'workspace':str(workspace),'role':'analyst','workflow_policy':CLI_SKILL_REVIEW})
    request={'op':'context_read','args':{'ref':row['ref'],'offset_bytes':99},'call_id':'specific-read'}
    result=subprocess.run([sys.executable,'-m','dataelf.context.bridge',str(task)],input=json.dumps(request),
                          cwd=tmp_path,env={**os.environ,'PYTHONPATH':str(ROOT)},text=True,capture_output=True,timeout=30)
    assert result.returncode==1
    rejection=json.loads(result.stdout)['error']
    assert (rejection['code'],rejection['classification'],rejection['call_id'])==(
        'CONTEXT_INVALID_OFFSET','request_rejected','specific-read')
    log=[json.loads(line) for line in (tmp_path/'context_offload.jsonl').read_text().splitlines()]
    assert any(row.get('event')=='request_rejected' and row.get('call_id')=='specific-read' for row in log)
    assert not any(row['event'] in {'initialization_failed','offload_failed','operation_failed'} for row in log)
    store=ArchiveStore(workspace,'analysis_author');assert store.db.execute('SELECT count(*) FROM events').fetchone()[0]==1;store.close()


def test_large_archive_page_io_across_sessions(tmp_path, monkeypatch):
    """Measure actual file bytes returned, not the textual size of a receipt."""
    from dataelf.context.index import BLOCK_BYTES, ContentIndex

    phrase = '中文报告🙂 — données: 東京 / 1.25\n'.encode()
    data = phrase * ((8 * 1024 * 1024) // len(phrase) + 1)
    store = ArchiveStore(tmp_path, 'analysis_author')
    row = store.save(data, raw=True)
    digest = hashlib.sha256(data).hexdigest()
    try:
        blocks = store.db.execute('SELECT count(*) FROM object_blocks WHERE hash=?', (digest,)).fetchone()[0]
        assert blocks == (len(data) + BLOCK_BYTES - 1) // BLOCK_BYTES
    finally:
        store.close()

    reads = []
    pread = os.pread

    def count(fd, count, offset):
        value = pread(fd, count, offset)
        reads.append(len(value))
        return value

    def forbid(*args, **kwargs):
        pytest.fail("a fresh session re-indexed or loaded the entire object during pagination")

    monkeypatch.setattr(os, 'pread', count)
    monkeypatch.setattr(ArchiveStore, 'bytes', forbid)
    monkeypatch.setattr(ContentIndex, 'scan', forbid)
    store = ArchiveStore(tmp_path, 'analysis_author')
    try:
        first = store.read(row['ref'], max_bytes=4096)
    finally:
        store.close()
    store = ArchiveStore(tmp_path, 'analysis_author')
    try:
        page = store.read(**first['next_request']['arguments'])
        two_reads = sum(reads)
        assert 0 < two_reads <= 256 * 1024
        restored = hashlib.sha256(first['text'].encode())
        pages = 1
        while True:
            pages += 1
            restored.update(page['text'].encode())
            if page['eof']:
                break
            page = store.read(**page['next_request']['arguments'])
        assert restored.hexdigest() == row['hash'] == digest
        assert page['end_bytes'] == len(data)
        assert len(data) <= sum(reads) <= 2 * len(data)
        (tmp_path / 'archive-page-io.json').write_text(json.dumps({
            'size_bytes': len(data), 'two_page_bytes': two_reads,
            'sequential_bytes': sum(reads), 'pages': pages,
        }) + '\n')
    finally:
        store.close()


@pytest.mark.parametrize('damage', ['middle', 'last', 'append', 'truncate'])
def test_changed_archive_bytes_rejected_on_affected_page(tmp_path, damage):
    from dataelf.context.index import BLOCK_BYTES

    store = ArchiveStore(tmp_path, 'analysis_author')
    try:
        data = b'a' * (5 * BLOCK_BYTES + 313)
        row = store.save(data, raw=True)
        file = store.root / 'objects' / row['hash']
        offset = len(data) // 2 if damage == 'middle' else len(data) - 1
        with file.open('r+b') as stream:
            if damage in {'middle', 'last'}:
                stream.seek(offset)
                stream.write(b'b')
            elif damage == 'append':
                stream.seek(0, os.SEEK_END)
                stream.write(b'!')
                offset = 0
            else:
                stream.truncate(len(data) - 1)
                offset = 0
        with pytest.raises(ArchiveError, match='CONTEXT_CONTENT_CORRUPT'):
            store.read(row['ref'], offset_bytes=offset)
    finally:
        store.close()


def test_incremental_index_encoding_search_and_history(tmp_path, monkeypatch):
    from dataelf.context.index import BLOCK_BYTES, ContentIndex

    store = ArchiveStore(tmp_path, 'analysis_author')
    # The first UTF-8 sequence spans a block boundary. The search term does too.
    prefix = b'a' * (BLOCK_BYTES - 1)
    good = store.save(prefix + '中文'.encode() + b'z', raw=True)
    bad = store.save(prefix + b'\xf0\x9fX', raw=True)
    unfinished = store.save(prefix + b'\xf0\x9f', raw=True)
    with store.db:
        store.db.execute('DELETE FROM object_index WHERE hash=?', (good['hash'],))
        store.db.execute('DELETE FROM object_blocks WHERE hash=?', (good['hash'],))
    store.close()

    store = ArchiveStore(tmp_path, 'analysis_author')
    try:
        assert store.read(good['ref'], offset_bytes=len(prefix), max_bytes=4)['text'] == '中'
        with pytest.raises(ArchiveError, match='CONTEXT_INVALID_OFFSET'):
            store.read(good['ref'], offset_bytes=len(prefix) + 1)
        for row in (bad, unfinished):
            with pytest.raises(ArchiveError, match=rf'CONTEXT_ENCODING_UNSUPPORTED.*byte {len(prefix)}'):
                store.read(row['ref'])
        assert store.db.execute('SELECT count(*) FROM object_blocks WHERE hash=?', (good['hash'],)).fetchone()[0] == 2
        monkeypatch.setattr(ContentIndex, 'scan', lambda *args: pytest.fail('re-scanned a migrated index'))
        search = store.find(keyword='a中')
        assert [x['ref'] for x in search['items']] == [good['ref']]
        assert set(search['unsupported_encoding_refs']) == {bad['ref'], unfinished['ref']}
    finally:
        store.close()


def test_native_and_registered_files_index_on_ingest(tmp_path, monkeypatch):
    from dataelf.context.index import ContentIndex
    from dataelf.domains.ai_index.evidence import EvidenceCatalog

    temp = tmp_path / '.pi-tmp'
    temp.mkdir()
    native = temp / 'pi-bash-0123456789abcdef.log'
    native.write_bytes(b'n' * 70000)
    original = tmp_path / 'source.json'
    original.write_text(json.dumps({'key': 'z' * 70000}))
    source = EvidenceCatalog(tmp_path).import_file(original, role='ontology_author')
    store = ArchiveStore(tmp_path, 'ontology_author')
    try:
        row = store.import_native(native, session='fixture', call_id='one')
        registered = store.register_existing(source['response_file'], source['response_hash'])
        monkeypatch.setattr(ContentIndex, 'scan', lambda *args: pytest.fail('missing ingestion index'))
        for item in (row, registered):
            assert store.read(item['ref'], offset_bytes=66000)['text']
    finally:
        store.close()


def test_dedup_and_legacy_upgrade_reject_corrupt_bytes(tmp_path):
    store = ArchiveStore(tmp_path, 'analysis_author')
    try:
        original = b'x' * 150000
        row = store.save(original, raw=True)
        object_path = store.root / 'objects' / row['hash']
        with object_path.open('r+b') as source:
            source.seek(74999)
            source.write(b'y')
        with pytest.raises(ArchiveError, match='CONTEXT_CONTENT_CORRUPT'):
            store.save(original, raw=True)
        temporary = tmp_path / '.pi-tmp'
        temporary.mkdir()
        native = temporary / 'pi-bash-abcdef0123456789.log'
        native.write_bytes(original)
        with pytest.raises(ArchiveError, match='CONTEXT_CONTENT_CORRUPT'):
            store.import_native(native, session='fixture', call_id='duplicate')
        assert list((store.root / 'objects').iterdir()) == [object_path]
        with store.db:
            store.db.execute('DELETE FROM object_index WHERE hash=?', (row['hash'],))
            store.db.execute('DELETE FROM object_blocks WHERE hash=?', (row['hash'],))
        with pytest.raises(ArchiveError, match='CONTEXT_CONTENT_CORRUPT'):
            store.read(row['ref'])
        assert store.db.execute('SELECT count(*) FROM object_index').fetchone()[0] == 0
        assert store.db.execute('SELECT count(*) FROM events').fetchone()[0] == 1
    finally:
        store.close()


@pytest.mark.parametrize('payload,details,expected', [
    ('output without upstream flags', ['opaque detail'], None),
    ({'records': [0]}, {'truncated': False}, None),
    ({'truncated': False, 'next_request': None}, {}, True),
    ({'truncated': False}, {'truncation': {'truncatedBy': 'bytes'}}, False),
    ({'truncated': False}, {'has_more': True}, False),
    ({'truncated': False, 'next_page': 0}, {}, False),
    ({'truncated': False, 'next_offset': 0}, {}, False),
    ({'truncated': False}, {'next_field_offset': 0}, False),
    ({'truncated': False}, {'next_cursor': ''}, False),
    ({'truncated': True}, {}, False),
    ({'truncated': False}, {'truncated': True}, False),
    ({'truncated': True, 'next_request': {'tool':'analysis_read','arguments':{'path':'scratch/r/execution.json','offset':0}}}, {}, False),
])
def test_return_completeness_is_independent_of_archived_bytes(tmp_path, payload, details, expected):
    text = payload * 1000 if isinstance(payload, str) else json.dumps({'stdout': 'z'*16000, **payload})
    store = ArchiveStore(tmp_path, 'analysis_reviewer')
    event = {'toolName': 'analysis_verify', 'toolCallId': 'complete-flags',
             'content': [{'type': 'text', 'text': text}], 'details': details}
    try:
        receipt = persist(store, event, 's', 'custom_text')
        assert receipt['saved_return_complete'] is True
        page = store.read(receipt['ref'], offset_bytes=len(text.encode()))
        assert page['eof'] and page['next_request'] is None
        for item in (receipt, page, json.loads(store.get(receipt['ref'])['metadata'])):
            if expected is None:
                assert 'original_complete' not in item
            else:
                assert item['original_complete'] is expected
            if isinstance(payload, dict) and isinstance(payload.get('next_request'), dict):
                assert item['original_tool_next_request'] == payload['next_request']
            else:
                assert 'original_tool_next_request' not in item
    finally:
        store.close()


def test_old_optimistic_claim_is_omitted_until_a_verified_replay(tmp_path):
    store = ArchiveStore(tmp_path, 'analysis_reviewer')
    try:
        result = {'truncated': True, 'stdout': 'x'*16000, 'next_request': {'tool': 'analysis_read', 'arguments': {'path': 'scratch/r/execution.json'}}}
        text = json.dumps(result)
        row = store.save(text.encode(), raw=True, session='s', call_id='call', tool='analysis_verify',
                         metadata={'handling':'custom_text','original_complete':True})
        assert 'original_complete' not in store.read(row['ref'])
        event = {'toolName': 'analysis_verify', 'toolCallId': 'call', 'content': [{'type':'text','text':text}]}
        repaired = persist(store, event, 's', 'custom_text')
        assert repaired['ref'] == row['ref'] and repaired['content_hash'] == row['hash']
        assert repaired['original_complete'] is False
        assert store.read(row['ref'])['original_tool_next_request'] == result['next_request']
        assert persist(store, event, 's', 'custom_text') == repaired
        assert store.db.execute('SELECT count(*) FROM events').fetchone()[0] == 1
    finally:
        store.close()


@pytest.mark.parametrize('page_info,record_count,outer_info,incomplete', [
    ({'page': 1, 'size': 10, 'total': 1}, 1, {}, False),
    ({'page': 1, 'size': 2, 'total': 5}, 2, {}, True),
    ({'page': 1, 'total_pages': 2}, None, {}, True),
    ({'total_pages': 2}, None, {}, True),
    ({'page': 2, 'total_pages': 2}, None, {}, True),
    ({'page': 1, 'size': 2, 'total': 5}, None, {}, True),
    ({'total': 3}, 2, {}, True),
    ({'has_more': True}, None, {}, True),
    ({'next_page': 2}, None, {}, True),
    ({'next_cursor': 'more'}, None, {}, True),
    ({'next_offset': 2}, None, {}, True),
    ({'next_page': None, 'next_cursor': '', 'has_more': False}, None, {}, False),
    ({'page': True, 'total_pages': 2, 'size': True, 'total': True}, False, {}, False),
    ({'page': '1', 'size': '2', 'total': '5'}, '2', {}, False),
    ({'next_request': {'tool': 'fetch_more', 'arguments': {'page': 2}}}, None, {}, True),
    ({'next_request': {'tool': 'ai_index_read', 'arguments': {}}}, None, {}, False),
    ({}, None, {'truncation': {'truncatedBy': 'bytes'}}, True),
    ({}, None, {'truncated': True}, True),
    ({}, None, {'pagination': {'has_more': True}}, True),
])
def test_registered_response_read_link_and_upstream_coverage(tmp_path, page_info, record_count, outer_info, incomplete):
    from dataelf.domains.ai_index.evidence import EvidenceCatalog
    source = tmp_path / 'input.json'
    raw = b'{"facts":[{"id":1}]}'
    source.write_bytes(raw)
    registration = EvidenceCatalog(tmp_path).import_file(source, role='ontology_author')
    native = {'tool':'ai_index_read','arguments':{'query_id':registration['query_id']}}
    value = {'query': {**registration, 'record_count':record_count, 'pagination':page_info},
             'next_request':native, **outer_info}
    event = {'toolName':'ai_index_query', 'toolCallId':'query-one',
             'content':[{'type':'text','text':json.dumps(value)}], 'details':value}
    store = ArchiveStore(tmp_path, 'ontology_author')
    try:
        receipt = persist(store, event, 'session', 'existing_source')
        assert receipt['saved_return_complete'] is True
        read = store.read(receipt['ref'])
        assert read['eof'] and read['text'].encode() == raw
        assert hashlib.sha256(raw).hexdigest() == receipt['content_hash'] == read['content_hash']
        meta = json.loads(store.get(receipt['ref'])['metadata'])
        assert meta['completeness_version'] == 2
        for item in (meta, receipt, read, store.find()['items'][0]):
            assert item['native_read'] == native
            if incomplete:
                assert item['original_complete'] is False
            else:
                assert 'original_complete' not in item
        assert persist(store, event, 'session', 'existing_source') == receipt
    finally:
        store.close()


@pytest.mark.parametrize('total', [1, 5])
def test_existing_source_replay_upgrades_ambiguous_local_read_flag(tmp_path, total):
    from dataelf.domains.ai_index.evidence import EvidenceCatalog
    path = tmp_path / 'saved.json'
    path.write_text('{"data":[1]}')
    source = EvidenceCatalog(tmp_path).import_file(path, role='analysis_author')
    native = {'tool':'ai_index_read', 'arguments':{'query_id':source['query_id']}}
    value = {'query': {**source, 'record_count':1, 'pagination': {'page':1,'size':1,'total':total}},
             'next_request': native}
    event = {'toolName':'ai_index_query','toolCallId':'original-call','details':value,
             'content':[{'type':'text','text':json.dumps(value)}]}
    store = ArchiveStore(tmp_path, 'analysis_author')
    try:
        first = persist(store, event, 'existing-session', 'existing_source')
        row = store.get(first['ref'])
        old = json.loads(row['metadata'])
        old.pop('completeness_version')
        old['original_complete'] = False  # Old implementation mistook the local read link for upstream pagination.
        with store.db:
            store.db.execute('UPDATE events SET metadata=? WHERE ref=?', (json.dumps(old), row['ref']))
        assert 'original_complete' not in store.read(first['ref'])
        assert 'original_complete' not in store.find()['items'][0]
        assert persist(store, event, 'existing-session', 'existing_source') == first
        assert persist(store, event, 'existing-session', 'existing_source') == first
        for item in (store.read(first['ref']), store.find()['items'][0]):
            assert item['native_read'] == native
            if total > 1:
                assert item['original_complete'] is False
            else:
                assert 'original_complete' not in item
        assert json.loads(store.get(first['ref'])['metadata'])['completeness_version'] == 2
        assert store.db.execute('SELECT count(*) FROM events').fetchone()[0] == 1
    finally:
        store.close()


def test_bridge_and_pi_keep_diagnostics_out_of_business_output(tmp_path):
    """A misplaced task file cannot turn a declared business filename into an event log."""
    workspace = tmp_path / "workspace"
    directory = workspace / "context"
    directory.mkdir(parents=True)
    report = directory / "context_offload.jsonl"
    report.write_bytes(b'{"kind":"business"}\n')
    task = directory / "context.json"
    task.write_text(json.dumps({"workspace": str(workspace), "role": "analyst",
                               "workflow_policy": "cli_skill_review_v1"}))
    env = {key: os.environ[key] for key in ("PATH", "LANG", "TMPDIR") if key in os.environ}
    env.update(HOME=str(tmp_path), PI_SKIP_VERSION_CHECK="1", PI_TELEMETRY="0",
               DATAELF_ANALYSIS_CONTEXT=str(task), DATAELF_PYTHON=sys.executable,
               DATAELF_CONTEXT_OPTIONS="{}", DATAELF_CONTEXT_OFFLOAD="1", PYTHONPATH=str(ROOT))
    setup = subprocess.run([sys.executable, "-m", "dataelf.context.bridge", str(task)],
                           input='{"op":"setup"}', capture_output=True, text=True, env=env, check=True, timeout=45)
    assert json.loads(setup.stdout)["diagnostic_path"] is None
    assert '"event": "initialized"' in setup.stderr

    script = tmp_path / "pi-log-check.mjs"
    script.write_text("""
const {default: install} = await import(process.argv[2]);
const names = [];
install({registerTool: tool => names.push(tool.name), on: () => {}});
console.log(JSON.stringify(names));
process.exit(0);
""")
    node = subprocess.run(["node", "--experimental-strip-types", str(script),
                           (ROOT / "dataelf/context/runtime.ts").as_uri()],
                          cwd=tmp_path, text=True, capture_output=True, env=env, check=True, timeout=45)
    assert set(json.loads(node.stdout)) == {"context_read", "context_find"}
    assert '"event":"extension_installed"' in node.stderr
    assert report.read_bytes() == b'{"kind":"business"}\n'
