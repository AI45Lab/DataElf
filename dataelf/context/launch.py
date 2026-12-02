"""Prepare optional archive resources once before composing a role's model input."""
from contextlib import closing
from dataclasses import dataclass
import json
import os
import sys
from pathlib import Path

from dataelf.discovery.artifacts import authorize_diagnostic_log
from dataelf.discovery.policies import context_offload_enabled
from .config import ContextConfig, KEY, resolve
from .diagnostics import clean, record
from .store import ArchiveStore
from .tools import schemas

EXTENSION = Path(__file__).with_name("runtime.ts")
TOOLS = ("context_read", "context_find")
FLAG = "DATAELF_CONTEXT_OFFLOAD"


@dataclass(frozen=True)
class RoleActivation:
    options: ContextConfig
    tmpdir: str | None = None
    ready: bool = False


def task_environment(env, workspace):
    workspace = Path(workspace).resolve()
    temporary = workspace / ".pi-tmp"
    temporary.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(temporary, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            raise ValueError("task temporary directory is owned by another user")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    env["TMPDIR"] = str(temporary)


def register_session_log(workspace, log_path) -> Path | None:
    try:
        return authorize_diagnostic_log(workspace, log_path)
    except (OSError, ValueError) as error:  # Includes ArtifactContractError.
        diagnostic = clean({"event": "diagnostic_registration_failed", "error_type": type(error).__name__,
                            "errno": getattr(error, "errno", None), "reason": str(error)})
        try:
            print("CONTEXT_DIAGNOSTIC " + json.dumps(diagnostic, ensure_ascii=False), file=sys.stderr)
        except (OSError, ValueError):
            pass  # A full or closed stderr must not stop the role either.
        return None


def activate_role(task, *env_layers, workspace=None, context_path=None, role=None,
                  diagnostic_attempted=False) -> RoleActivation:
    """Bind the prompt, tools, and child environment to one readiness decision."""
    if not context_offload_enabled(task):
        return RoleActivation(ContextConfig(enabled=False, result_offload_enabled=False))
    options = resolve(*env_layers)
    if not options.enabled:
        return RoleActivation(options.model_copy(update={"result_offload_enabled": False}))

    envelope = task if isinstance(task, dict) else {}
    if workspace is None:
        workspace = envelope.get("workspace") or envelope.get("request", {}).get("workspace")
    if workspace is None:
        return RoleActivation(options, ready=True)

    from .bridge import _identity, archive_source_tools

    if context_path is not None and not diagnostic_attempted:
        register_session_log(workspace, Path(context_path).with_name("context_offload.jsonl"))

    role_id = role or "analysis_author"
    try:
        if isinstance(task, dict):
            _, role_id = _identity({**envelope, "workspace": workspace,
                                    "role": role or envelope.get("role", "analyst")})
        env = {}
        task_environment(env, workspace)
        with closing(ArchiveStore(workspace, role_id, journal_mode=options.sqlite_journal_mode,
                                  graph_root=envelope.get("graph_root"))):
            archive_source_tools(workspace)
        return RoleActivation(options, tmpdir=env["TMPDIR"], ready=True)
    except Exception as error:
        if context_path is not None:
            record(context_path, "initialization_failed", workspace=workspace, role=role_id,
                   operation="activate_role", code=getattr(error, "code", "CONTEXT_ACTIVATION_FAILED"),
                   error_type=type(error).__name__, reason=str(error),
                   sqlite_errorname=getattr(error, "sqlite_errorname", None))
        return RoleActivation(options.model_copy(update={"enabled": False, "result_offload_enabled": False}))


def role_options(task, *env_layers, workspace=None):
    """Compatibility wrapper for callers that only consume the archive options."""
    return activate_role(task, *env_layers, workspace=workspace).options


def prompt_registry(business_tools, options):
    """Add extension-owned schemas only to the composed, model-visible registry."""
    if not options.enabled:
        return business_tools
    return {**business_tools, **schemas()}


def configure(env, task, workspace, activation=None, *, context_path=None):
    if not isinstance(activation, RoleActivation):
        layers = [env]
        if activation is not None:
            layers.append({KEY: activation.model_dump_json()})
        activation = activate_role(task, *layers, workspace=workspace, context_path=context_path)
    env[KEY] = activation.options.model_dump_json()
    if not activation.ready:
        env.pop(FLAG, None)
        return False
    if activation.tmpdir is not None:
        env["TMPDIR"] = activation.tmpdir
    env[FLAG] = "1"
    return True
