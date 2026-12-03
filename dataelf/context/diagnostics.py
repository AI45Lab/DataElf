"""Small append-only activation and operation records, independent of SQLite."""
import hashlib,importlib.metadata,json,os,re,subprocess,sys,time,stat
from pathlib import Path

from dataelf.discovery.artifacts import ArtifactContractError, is_context_diagnostic_log

def sensitive_key(key):
    # Split common environment/JSON naming conventions without matching "keyword".
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key))
    return re.search(r"(?:^|[^a-z0-9])(?:api[_-]?key|secret|password|passwd|token|authorization|private[_-]?key|access[_-]?key)(?:$|[^a-z0-9])", name, re.I) is not None or name.lower() == "key"


def clean(value):
    if isinstance(value,dict):return {k:('[redacted]' if sensitive_key(k) else clean(v)) for k,v in value.items()}
    if isinstance(value,list):return [clean(v) for v in value]
    if not isinstance(value,str):return value
    for k,v in os.environ.items():
        if sensitive_key(k) and len(v)>7:value=value.replace(v,'[redacted]')
    return re.sub(r'https?://[^\s\"\']+','[redacted-url]',value)

def diagnostic_target(path, workspace):
    """Return the canonical destination approved for both Python and Pi writers."""
    parent = Path(path).parent
    try:
        target = parent.resolve() / "context_offload.jsonl"
        if workspace is not None:
            root = Path(workspace).resolve()
            if target.is_relative_to(root):
                if not is_context_diagnostic_log(target, root):
                    return None
            elif parent.absolute().is_relative_to(root):
                return None  # A session directory inside the workspace points outside it.
        return target
    except (OSError, RuntimeError, ArtifactContractError):
        return None


def record(path,event,*,workspace=None,**fields):
    row=clean({'event':event,'time':time.time(),**fields})
    try:
        target = diagnostic_target(path, workspace)
        if target is None:
            raise OSError('outside a host session directory')
        fd=os.open(target,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
        try:
            info=os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:
                raise OSError('diagnostics must be a regular file')
            os.write(fd,(json.dumps(row,ensure_ascii=False)+'\n').encode())
        finally:os.close(fd)
    except OSError:print('CONTEXT_DIAGNOSTIC '+json.dumps(row),file=sys.stderr)

def identity():
    import dataelf
    root=Path(__file__).resolve().parents[2]
    try:head=subprocess.check_output(['git','-C',str(root),'rev-parse','HEAD'],stderr=subprocess.DEVNULL,text=True,timeout=2).strip() if (root/'.git').exists() else None
    except (OSError,subprocess.SubprocessError):head=None
    try:
        package_version=importlib.metadata.version('dataelf')
    except importlib.metadata.PackageNotFoundError:
        package_version=None
    return {'python':sys.executable,'module':dataelf.__file__,'context_module':__file__,'cwd':os.getcwd(),'git_head':head,
        'package_version':package_version,
        'resources':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.iterdir() if p.suffix in ('.py','.ts')}}
