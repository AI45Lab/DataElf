"""Only persistence; Pi owns preview generation. No history or request traversal."""
import hashlib
import json
from .errors import ArchiveError


_CONTINUATIONS = ('next_request', 'next_offset', 'next_field_offset', 'next_cursor', 'next_page')


def _upstream_facts(details, parsed=None):
    sources = [value for value in (details, parsed) if isinstance(value, dict)]
    incomplete = (isinstance(details, dict) and bool(details.get('truncation'))) or any(
        value.get('truncated') is True or value.get('has_more') is True
        or any(value.get(key) is not None for key in _CONTINUATIONS)
        for value in sources
    )
    facts = {}
    if incomplete:
        facts['original_complete'] = False
    elif isinstance(parsed, dict) and parsed.get('truncated') is False:
        facts['original_complete'] = True
    if isinstance(parsed, dict) and isinstance(parsed.get('next_request'), dict):
        facts['original_tool_next_request'] = parsed['next_request']
    return facts


def _partial_page_counts(counts):
    page, size = counts.get('page'), counts.get('size')
    total, total_pages, count = counts.get('total'), counts.get('total_pages'), counts.get('record_count')
    if type(page) is int and page > 1:
        return True
    if type(total_pages) is int and ((page is None and total_pages > 1)
                                     or (type(page) is int and page < total_pages)):
        return True
    if type(total) is int:
        if type(count) is int and count < total:
            return True
        if type(page) is int and page >= 1 and type(size) is int and size >= 1 and page * size < total:
            return True
    return False


def _existing_source_facts(details, value, readers):
    """Infer partial coverage only from explicit source-side signals."""
    record = value.get('query')
    pagination = record.get('pagination') if isinstance(record, dict) else None
    if not isinstance(pagination, dict) or not pagination:
        pagination = value.get('pagination')
    if isinstance(details, dict) and details.get('truncation'):
        return {'original_complete': False}
    counts = {}
    for part in (details, value, record, pagination):
        if not isinstance(part, dict):
            continue
        if part.get('truncated') is True or part.get('has_more') is True:
            return {'original_complete': False}
        for key in ('next_page', 'next_cursor', 'next_offset'):
            marker = part.get(key)
            if isinstance(marker, str):
                marker = marker.strip()
            # A numeric zero may be the upstream's continuation offset.
            if type(marker) is int or marker:
                return {'original_complete': False}
        request = part.get('next_request')
        if isinstance(request, dict):
            tool = request.get('tool')
            if isinstance(tool, str) and tool.strip() and tool not in readers:
                return {'original_complete': False}
        if _partial_page_counts(part):
            return {'original_complete': False}
        # A registration may report record_count alongside the file identity
        # and the page/size/total in its nested pagination object.
        counts.update((key, part[key]) for key in ('page', 'size', 'total', 'total_pages', 'record_count')
                      if key in part and part[key] is not None)
    return {'original_complete': False} if _partial_page_counts(counts) else {}


def _refresh_legacy_metadata(store, row, facts):
    # Replayed tool data and verified bytes allow recalculating old completeness
    # metadata in place. The event ID, immutable object and permissions survive.
    meta = json.loads(row['metadata'])
    if meta.get('completeness_version') != 2:
        meta.pop('original_complete', None)
        meta.update(facts, completeness_version=2)
        row['metadata'] = json.dumps(meta)
        with store.db:
            store.db.execute('UPDATE events SET metadata=? WHERE ref=?', (row['metadata'], row['ref']))


def return_facts(metadata):
    """Expose only completeness claims supported by the stored metadata version."""
    result = {}
    complete = metadata.get('original_complete')
    if metadata.get('nature') == 'original_source':
        # Old registrations treated the link to the saved response as another
        # upstream page. Until replay, that historical False is ambiguous.
        if complete is False and metadata.get('completeness_version') == 2:
            result['original_complete'] = False
    elif complete is False or (complete is True and (
            metadata.get('completeness_version') == 2
            or metadata.get('handling') in ('native_file_persist', 'native_file_reuse'))):
        result['original_complete'] = complete
    if isinstance(metadata.get('original_tool_next_request'), dict):
        result['original_tool_next_request'] = metadata['original_tool_next_request']
    return result


def persist(store,event,session,kind):
    tool=event['toolName'];call=event['toolCallId']
    # A repeated event from the same runtime session may reuse its receipt.
    prior=store.db.execute('SELECT * FROM events WHERE role=? AND session=? AND call_id=? AND tool=? AND kind=? ORDER BY seq DESC LIMIT 1',
        (store.role,session,call,tool,'tool_result')).fetchone() if call else None
    if kind=='custom_text':
        blocks=event.get('content',[])
        if len(blocks)!=1 or blocks[0].get('type')!='text' or not isinstance(blocks[0].get('text'),str):
            raise ArchiveError('CONTEXT_UNSUPPORTED_CONTENT','only a complete single text block can use text offload')
        text = blocks[0]['text']
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            parsed = None
        facts = _upstream_facts(event.get('details'), parsed)
        data = text.encode('utf-8')
        if prior:
            if prior['hash']!=hashlib.sha256(data).hexdigest():raise ArchiveError('CONTEXT_EVENT_CONFLICT','same call ID returned different content')
            store.verify(prior['ref']);row=dict(prior)
            _refresh_legacy_metadata(store, row, facts)
        else:
            row=store.save(data,raw=True,session=session,call_id=call,tool=tool,
                metadata={'representation':'original tool text bytes','nature':'computed_result','is_error':bool(event.get('isError')),
                          'handling':kind,'completeness_version':2,**facts})
    elif kind=='native_file':
        if tool!='bash':raise ArchiveError('CONTEXT_UNSAFE_PATH','native output import is limited to Bash')
        if prior:
            meta=json.loads(prior['metadata'])
            if event['details']['fullOutputPath']!=meta.get('native_source_path'):
                raise ArchiveError('CONTEXT_EVENT_CONFLICT','same call ID changed its native output file')
            store.verify(prior['ref']);row=dict(prior)
        else:row=store.import_native(event['details']['fullOutputPath'],session=session,call_id=call)
    elif kind=='existing_source':
        from dataelf.discovery.domain_services import source_readers, source_writers
        if tool not in source_writers(store.workspace):raise ArchiveError('CONTEXT_UNSAFE_PATH','not a source registration tool')
        value=json.loads(event['content'][0]['text']);record=value['query']
        native_read = value.get('next_request')
        facts = _existing_source_facts(event.get('details'), value, set(source_readers(store.workspace)))
        # This is original source bytes, not a claim that a paged rendering is raw.
        if prior:
            if prior['hash']!=record['response_hash'] or json.loads(prior['metadata']).get('existing_path')!=record['response_file']:
                raise ArchiveError('CONTEXT_EVENT_CONFLICT','same call ID changed its registered source')
            store.verify(prior['ref']);row=dict(prior)
            _refresh_legacy_metadata(store, row, {**facts, 'native_read': native_read})
        else:
            row=store.register_existing(record['response_file'],record['response_hash'],session=session,tool=tool,
                native_read=native_read,call_id=call,original_complete=facts.get('original_complete'))
    else:raise ValueError('unknown offload kind')
    meta=json.loads(row['metadata'])
    return {'ref':row['ref'],'content_hash':row['hash'],'total_bytes':row['size'],
        'saved_return_complete':True,**return_facts(meta),
        **({'native_read':meta['native_read']} if 'native_read' in meta else {}),
        'representation':meta.get('representation',meta.get('fidelity')),'handling':meta.get('handling',kind),
        'persistent_path':str(store.root/'objects'/row['hash']) if kind=='native_file' else None,
        'next_request':{'tool':'context_read','arguments':{'ref':row['ref'],'max_bytes':4096}}}
