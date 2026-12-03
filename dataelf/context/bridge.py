"""Task-bound persistence and read bridge used by the Pi extension."""
import json
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from dataelf.discovery import domain_services
from dataelf.discovery.policies import context_offload_enabled
from .config import resolve
from .diagnostics import clean, diagnostic_target, identity as build_identity, record
from .errors import ArchiveError
from .store import ArchiveStore
from .tools import schemas, execute


def _identity(task):
    if not context_offload_enabled(task):
        raise ValueError("context capability not enabled for this workflow")
    workspace = task.get("workspace") or task.get("request", {}).get("workspace")
    if not workspace:
        raise ValueError("missing task workspace")
    family = "ontology" if "request" in task else "analysis"
    role = family + ("_reviewer" if task["role"].endswith("reviewer") else "_author")
    binding = task.get("review_object_hash") or task.get("candidate_hash") or (task.get("submission") or {}).get("submission_hash")
    if role.endswith("reviewer") and binding:
        role = f"{family}:{task.get('review_mode', 'formal')}:{binding}:reviewer"
    return workspace, role


def archive_source_tools(workspace):
    root = Path(workspace)
    if not (root / "domain_services.json").exists() and not (root / "job_spec.json").exists():
        return {"source_readers": (), "source_writers": ()}
    return {"source_readers": domain_services.source_readers(root),
            "source_writers": domain_services.source_writers(root)}


def identity(path):
    return _identity(json.loads(Path(path).read_text()))


REQUEST_ERRORS = {
    "CONTEXT_INVALID_ARGUMENTS", "CONTEXT_INVALID_CURSOR", "CONTEXT_INVALID_OFFSET",
    "CONTEXT_INVALID_SEQUENCE", "CONTEXT_REF_NOT_FOUND", "CONTEXT_PERMISSION_DENIED",
    "CONTEXT_ENCODING_UNSUPPORTED",
}


def main():
    path = role = operation = call_id = store = None
    try:
        if len(sys.argv) != 2:
            raise ValueError("expected one task context path")
        candidate = Path(sys.argv[1])
        task = json.loads(candidate.read_text())
        workspace, role = _identity(task)
        path = candidate  # A missing file or invalid task must never trigger a filesystem log.
        config = resolve()
        if not config.enabled:
            raise ValueError("context capability disabled")
        request = json.load(sys.stdin)
        operation = request["op"]
        call_id = request.get("call_id")
        args = request.get("args", {})
        started = time.monotonic()
        try:
            store = ArchiveStore(workspace, role, journal_mode=config.sqlite_journal_mode,
                                 graph_root=task.get("graph_root"))
        except Exception as error:
            record(path, "initialization_failed", workspace=workspace, role=role, operation=operation, call_id=call_id,
                   error_type=type(error).__name__, code=getattr(error, "code", None), reason=str(error),
                   sqlite_errorname=getattr(error, "sqlite_errorname", None))
            raise
        if operation == "setup":
            options = config.model_dump()
            registry = schemas()
            destination = diagnostic_target(path, workspace)
            result = {"diagnostic_path": str(destination) if destination else None, "config": options, "tools": registry, "storage": store.storage,
                      **archive_source_tools(workspace)}
            record(path, "initialized", workspace=workspace, role=role, workflow_policy=task.get("workflow_policy") or task.get("request", {}).get("workflow_policy"),
                   config=options, storage=store.storage, build=build_identity(),
                   review_binding=task.get("review_object_hash") or task.get("candidate_hash"))
        elif operation == "schemas":
            result = schemas()
        elif operation in ("context_read", "context_find"):
            result = execute(store, operation, args)
            record(path, operation, workspace=workspace, role=role, call_id=call_id, ref=args.get("ref"),
                   returned_bytes=len(result.get("text", "").encode()), items=len(result.get("items", [])),
                   elapsed_ms=(time.monotonic() - started)*1000)
        elif operation == "offload" and config.result_offload_enabled:
            from .offload import persist
            result = persist(store, **args)
            record(path, "persisted", workspace=workspace, role=role, tool=args["event"]["toolName"], ref=result["ref"],
                   handling=result["handling"], original_bytes=result["total_bytes"],
                   elapsed_ms=(time.monotonic() - started)*1000)
        else:
            raise ValueError("unsupported or disabled context operation")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as error:
        message = (json.dumps(error.errors(include_input=False, include_url=False), default=str)
                   if isinstance(error, ValidationError) else str(error))
        code = getattr(error, "code", "CONTEXT_INVALID_ARGUMENTS" if isinstance(error, ValidationError) else "CONTEXT_OPERATION_FAILED")
        value = {"code": code, "message": clean(message)[:600], "error_type": type(error).__name__,
                 "operation": operation, "call_id": call_id, "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
                 "sqlite_errorname": getattr(error, "sqlite_errorname", None)}
        rejected = operation in ("context_read", "context_find") and isinstance(error, (ArchiveError, ValidationError)) and code in REQUEST_ERRORS
        if rejected:
            value["classification"] = "request_rejected"
        if path:
            record(path, "request_rejected" if rejected else "operation_failed", workspace=workspace, role=role, **value)
        print(json.dumps({"error": value}, ensure_ascii=False))
        return 1
    finally:
        if store is not None:
            store.close()


if __name__ == "__main__":
    sys.exit(main())
