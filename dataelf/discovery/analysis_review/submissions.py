"""Byte snapshots, dependency binding and idempotent approved installation."""
import hashlib
import json
from pathlib import Path
import shutil
import uuid

from dataelf.discovery.artifacts import _diagnostic_snapshot, _registry_version, validate_outputs, resolve_business_path, workspace_files
from dataelf.discovery.contracts import OutputContract
from dataelf.ontology.sources import digest, file_hash
from dataelf.ontology.graph.store import write_json
from .contracts import POLICY_VERSION


def validate_submission(workspace, contract, spec, *, service_workspace=None):
    from dataelf.discovery.domain_services import services
    return services({"workspace": str(service_workspace or workspace), "spec": spec}).validate_submission(workspace, contract, spec)


def selected_files(workspace, graph_root=None, graph_refs=(), *, folders):
    workspace = Path(workspace).resolve()
    while True:
        snapshot = _diagnostic_snapshot(workspace)
        files = _selected_files(workspace, graph_root, graph_refs, folders, snapshot)
        if _registry_version(workspace) == snapshot[0]:
            return files


def _selected_files(workspace, graph_root, graph_refs, folders, snapshot):
    files={}
    for folder in folders:
        for path in workspace_files(workspace, business=True, folder=folder, reject_symlinks=True, _snapshot=snapshot):
            files[path.relative_to(workspace).as_posix()]=file_hash(path)
    if graph_refs:
        from dataelf.ontology.graph import GraphService
        service=GraphService(resolve_business_path(workspace, str(graph_root), _snapshot=snapshot), workspace)
        for ref in graph_refs:
            if not ref.get('revision_id') or ref.get('workspace_id'):raise ValueError('Analysis binds published revisions only')
            bundle = resolve_business_path(workspace, str(service.store.path(service.ref(ref))), _snapshot=snapshot)
            state=service.state(ref)
            if service.validate(ref).status!='valid':raise ValueError('Bound graph revision failed validation')
            review=state.get('review') or {}
            if review.get('candidate_hash')!=service.binding(state) or review.get('result',{}).get('verdict')!='approve':
                raise ValueError('Analysis requires the approved graph candidate')
            for path in workspace_files(workspace, business=True, folder=bundle, reject_symlinks=True, _snapshot=snapshot):
                files[path.relative_to(workspace).as_posix()]=file_hash(path)
    return files


def freeze(context, idempotency_key, response_path=None, graph_refs=None):
    import fcntl
    root=Path(context['workspace'])/'submissions';root.mkdir(parents=True,exist_ok=True)
    with (root/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return _freeze(context,idempotency_key,response_path,graph_refs)


def _freeze(context, idempotency_key, response_path=None, graph_refs=None):
    workspace=Path(context['workspace']).resolve();contract=OutputContract.model_validate(context['contract'])
    validate_submission(workspace,contract,context['spec'])
    from dataelf.ontology.graph.contracts import GraphRef
    refs=[GraphRef.model_validate(ref).model_dump(mode='json',exclude_none=True)
          for ref in (graph_refs if graph_refs is not None else context.get('graph_refs',[]))]
    if refs and not context.get('graph_root'):raise ValueError('No graph service supplied')
    from dataelf.discovery.domain_services import services
    while True:
        snapshot = _diagnostic_snapshot(workspace)
        files=_selected_files(workspace,context.get('graph_root'),refs,services(context).submission_dirs,snapshot)
        for relative,expected in context.get('protected_hashes',{}).items():
            if files.get(relative)!=expected:raise ValueError('Previously frozen evidence changed: '+relative)
        response=None
        if response_path:
            path=resolve_business_path(workspace,response_path,_snapshot=snapshot);response=path.read_text()
            files[path.relative_to(workspace).as_posix()]=file_hash(path)
        body={'files':files,'spec':context['spec'],'contract':context['contract'],
              'graph_refs':refs,'policy_version':POLICY_VERSION,'response':response,'previous_review':context.get('previous_review')}
        binding=digest(body);root=workspace/'submissions';root.mkdir(exist_ok=True)
        key=hashlib.sha256(idempotency_key.encode()).hexdigest();index=root/('key-'+key+'.json')
        if index.exists():
            previous=json.loads(index.read_text())
            if _registry_version(workspace) != snapshot[0]:
                continue
            if previous['submission_hash']!=binding:raise ValueError('Submission idempotency key conflict')
            return previous
        ident='submission_'+uuid.uuid4().hex[:16];staging=root/('.'+ident);staging.mkdir()
        try:
            for relative,expected in files.items():
                source=workspace/relative;target=staging/'files'/relative;target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(source,target)
                if file_hash(target)!=expected or file_hash(source)!=expected:raise ValueError('File changed while freezing: '+relative)
            validate_submission(staging/'files',contract,context['spec'],service_workspace=workspace)
            submission={**body,'submission_id':ident,'submission_hash':binding,
                        'parent_submission':context.get('parent_submission'),'idempotency_key':idempotency_key}
            write_json(staging/'manifest.json',submission)
        except (OSError, ValueError):
            # A newly registered log can change during a copy made from the
            # old file list. Only fail the submission for the current version.
            if _registry_version(workspace) == snapshot[0]:
                raise
        else:
            if _registry_version(workspace) == snapshot[0]:
                staging.rename(root/ident);write_json(index,submission)
                return submission
        finally:
            if staging.exists():shutil.rmtree(staging)


def verify(workspace, submission, *, live=True):
    workspace=Path(workspace);snapshot=workspace/'submissions'/submission['submission_id']/'files'
    body={k:submission[k] for k in ['files','spec','contract','graph_refs','policy_version','response','previous_review']}
    if digest(body)!=submission['submission_hash']:raise ValueError('Submission manifest hash changed')
    for relative,expected in submission['files'].items():
        if file_hash(snapshot/relative)!=expected:raise ValueError('Frozen submission changed: '+relative)
        if live and (not (workspace/relative).is_file() or file_hash(workspace/relative)!=expected):
            raise ValueError('Live report/evidence changed after submission: '+relative)
    return snapshot


def install(workspace, submission, decision, *, reviewer_evidence=None):
    from .contracts import check_decision
    workspace=Path(workspace);decision=check_decision(decision,submission,submission.get('previous_review'))
    if decision.verdict!='approve' or decision.task_assessment!='fulfilled':raise ValueError('Only fulfilled approval may complete')
    snapshot=verify(workspace,submission,live=True)
    if reviewer_evidence is not None:
        from dataelf.discovery.policies import skill_review
        if not skill_review(submission['spec']):raise ValueError('Supplemental review evidence requires the host policy')
        for relative,expected in reviewer_evidence.items():
            if file_hash(resolve_business_path(workspace,relative))!=expected:raise ValueError('Reviewer evidence changed')
    contract=OutputContract.model_validate(submission['contract'])
    validate_submission(snapshot,contract,submission['spec'],service_workspace=workspace)
    # All roles have stopped. Replace from approved bytes; a crash cannot mark
    # the job completed until every installed file hash is rechecked.
    from dataelf.discovery.domain_services import services
    writable_dirs = services({'workspace': str(workspace), 'spec': submission['spec']}).writable_dirs
    for relative in submission['files']:
        if not any(relative.startswith(folder.rstrip('/') + '/') for folder in writable_dirs):continue
        target=workspace/relative;temporary=target.with_name('.'+target.name+'.approved')
        shutil.copyfile(snapshot/relative,temporary);temporary.replace(target)
    verify(workspace,submission,live=True)
    write_json(workspace/'reviews/analysis/approved.json',{
        'submission_id':submission['submission_id'],'submission_hash':submission['submission_hash'],
        'decision':decision.model_dump(mode='json'),'files':submission['files'],'graph_refs':submission['graph_refs'],
        **({'reviewer_evidence':reviewer_evidence} if reviewer_evidence is not None else {})})
    return validate_outputs(workspace,contract)[0]
