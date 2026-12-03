"""Manifest-selected services at the source/prompt boundary.

The runtime never guesses a domain. Persisted task identity is used by tool
subprocesses, which do not share the caller's Python objects or registries.
"""

import fcntl
import json
import os
import tempfile
from importlib import import_module
from pathlib import Path
from .domain_registry import DomainRegistry


_UNSPECIFIED = object()


def _read_binding(path):
    if path.is_symlink():
        raise ValueError("Workspace service binding must not be a symlink")
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(binding, dict) or not isinstance(binding.get("domain"), str):
        raise ValueError("Invalid workspace service binding")
    return binding


def _resolve_entry(entry):
    if entry is None:
        return None
    if not isinstance(entry, str):
        raise ValueError("agent_services must use module:object syntax")
    module, separator, name = entry.partition(":")
    if not separator or not name.isidentifier() or not all(part.isidentifier() for part in module.split(".")):
        raise ValueError("agent_services must use module:object syntax")
    try:
        return getattr(import_module(module), name)
    except Exception as exc:
        raise ValueError(f"Cannot resolve agent_services entry {entry!r}") from exc


def bind(workspace, domain, *, agent_services=_UNSPECIFIED, registry=None, injected=False,
         confirm_migration: bool = False):
    """Publish a verified manifest entry once; preserve older domain-only callers."""
    workspace = Path(workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    path = workspace / "domain_services.json"
    value = {"domain": domain}
    if agent_services is not _UNSPECIFIED:
        value["agent_services"] = agent_services

    def validate_selection(*, historical):
        if not isinstance(confirm_migration, bool):
            raise ValueError("confirm_migration must be a boolean")
        if agent_services is _UNSPECIFIED:
            return
        if registry is not None and not injected and registry.load_manifest(domain).agent_services != agent_services:
            raise ValueError("Selected registry disagrees with the requested binding or migration")
        if historical and not confirm_migration:
            default_registry = DomainRegistry()
            external = injected or (registry is not None and registry.root.resolve() != default_registry.root.resolve())
            builtin = None
            if not external:
                try:
                    builtin = default_registry.load_manifest(domain)
                except FileNotFoundError:
                    pass
            if builtin is None or builtin.agent_services != agent_services:
                raise ValueError(
                    "Ambiguous historical workspace binding: only the domain name was saved. "
                    "Verify its original service, then use migrate_binding or bind(confirm_migration=True)."
                )
        _resolve_entry(agent_services)

    while True:
        existing = _read_binding(path)
        if existing is None:
            validate_selection(historical=False)
            # First publication never replaces a competing writer's binding.
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=workspace) as tmp:
                json.dump(value, tmp)
                tmp.write("\n")
                tmp.flush()
                try:
                    os.link(tmp.name, path)
                    return
                except FileExistsError:
                    continue

        if existing["domain"] != domain:
            raise ValueError("Workspace service identity cannot change")
        if agent_services is _UNSPECIFIED:
            return
        if "agent_services" in existing:
            if existing["agent_services"] != agent_services:
                raise ValueError("Workspace agent_services binding cannot change")
            return

        # Recheck the path under the old inode's lock before upgrading it.
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        with os.fdopen(fd, "r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if _read_binding(path) != existing:
                continue
            validate_selection(historical=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=workspace,
                                             delete=False) as tmp:
                try:
                    json.dump(value, tmp)
                    tmp.write("\n")
                    tmp.flush()
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            return


def migrate_binding(workspace, domain, *, agent_services, registry=None, injected=False):
    """Confirm the original service for a historical domain-only binding."""
    bind(workspace, domain, agent_services=agent_services, registry=registry,
         injected=injected, confirm_migration=True)


def _binding(context):
    if isinstance(context, (str, Path)):
        workspace = context
        domain = None
    else:
        request = context.get("request", {})
        workspace = context.get("workspace") or request.get("workspace")
        domain = next((part["domain"] for part in
                       (context, request, context.get("spec", {}), context.get("original_spec", {}))
                       if part.get("domain")), None)
    if workspace:
        binding = _read_binding(Path(workspace) / "domain_services.json")
        if binding is not None:
            if domain and domain != binding["domain"]:
                raise ValueError("Task domain disagrees with workspace service binding")
            return binding
        if not domain:
            spec = Path(workspace) / "job_spec.json"
            if spec.is_file():
                domain = json.loads(spec.read_text(encoding="utf-8"))["domain"]
    if not domain:
        raise ValueError("No domain service identity bound to workspace")
    return {"domain": domain}


def identity(context):
    return _binding(context)["domain"]


def _selected_services(context):
    binding = _binding(context)
    if "agent_services" in binding:
        entry = binding["agent_services"]
    else:
        try:
            entry = DomainRegistry().load_manifest(binding["domain"]).agent_services
        except FileNotFoundError as exc:
            raise ValueError(
                "Historical workspace has no saved agent_services. Verify its original domain registry "
                "or injected plugin, then use migrate_binding or bind(confirm_migration=True) before resuming."
            ) from exc
    return _resolve_entry(entry)


def services(context):
    selected = _selected_services(context)
    if selected is None:
        raise ValueError(f"Domain {identity(context)} has not declared agent_services")
    return selected


def _tool_names(context, field):
    names = getattr(_selected_services(context), field, ())
    if not isinstance(names, (tuple, list)) or any(not isinstance(name, str) or not name for name in names):
        raise ValueError(f"Invalid agent_services {field}: expected tool names")
    return tuple(names)


def source_readers(context):
    return _tool_names(context, "source_readers")


def source_writers(context):
    return _tool_names(context, "source_writers")


def evidence(workspace):
    return services(workspace).evidence(workspace)


def source_schemas(role, context):
    return services(context).source_schemas(role)


def source_dispatch(path, name, arguments):
    context = json.loads(Path(path).read_text())
    if name not in source_schemas(context["role"], context):
        raise ValueError("Source tool is not permitted for this role")
    return services(context).source_dispatch(path, name, arguments)


def descriptions(context):
    return services(context).descriptions()


def compose(role, context, tools):
    return services(context).compose(role, context, tools)


def input_manifest(role, system, task, tools, context):
    return services(context).input_manifest(role, system, task, tools, context)


def skills(context):
    return services(context).skills


def environment(context, path):
    return services(context).environment(path)
