"""
VMware vCenter / ESXi MCP Server

This MCP server enables working with a VMware vSphere inventory.
It provides tools for:
- Listing and inspecting virtual machines, hosts, clusters, datastores and networks
- Reading snapshots, recent tasks, events and triggered alarms
- Power operations on virtual machines (write mode only)
- Creating, reverting and deleting snapshots (write mode only)
- Entering and exiting host maintenance mode (write mode only)

Requirements:
- VCENTER_HOST: vCenter Server or ESXi host name (e.g., vcenter.your-domain.com)
- VCENTER_LOGIN: Your vSphere username (e.g., user@vsphere.local or DOMAIN\\user)
- Store your vSphere password in the OS keychain with --store-credentials password
- Write operations are disabled unless VCENTER_WRITE_ENABLED=true
"""

import argparse
import asyncio
import atexit
import os
import json
import ssl
import sys
import time
import getpass
import threading
import keyring
import keyring.errors
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, List, Literal
from urllib.parse import urlparse
from pydantic import BaseModel, Field, ConfigDict
from fastmcp import FastMCP
from pyVim.connect import SmartConnect, Disconnect
from pyVmomi import vim, vmodl

# MCP stdio may use the Windows ANSI code page rather than UTF-8.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# Initialize MCP server
mcp = FastMCP("vmware_vcenter_mcp")


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _normalize_host(value: str) -> str:
    """Accept both 'vcenter.example.com' and 'https://vcenter.example.com/ui'."""
    value = value.strip()
    if "://" in value:
        value = urlparse(value).hostname or ""
    return value.rstrip("/")


# Configuration
VCENTER_HOST = _normalize_host(os.getenv("VCENTER_HOST", ""))
VCENTER_PORT = int(os.getenv("VCENTER_PORT", "443"))
VCENTER_LOGIN = os.getenv("VCENTER_LOGIN", "")
VCENTER_CREDENTIAL_SERVICE = os.getenv("VCENTER_CREDENTIAL_SERVICE", "vcenter-mcp")
VCENTER_VERIFY_SSL = _env_bool("VCENTER_VERIFY_SSL", True)
VCENTER_CA_BUNDLE = os.getenv("VCENTER_CA_BUNDLE", "")
VCENTER_WRITE_ENABLED = _env_bool("VCENTER_WRITE_ENABLED", False)

# Singleton vSphere session
_service_instance: Optional[vim.ServiceInstance] = None
_service_instance_lock = threading.Lock()


def _get_keychain_secret(service: str, login: str, credential_type: str) -> str:
    """Load a credential from the operating system keychain."""
    if not login:
        raise ValueError(f"Missing vSphere login for the {credential_type}.")

    try:
        secret = keyring.get_password(service, login)
    except keyring.errors.KeyringError as error:
        raise RuntimeError(
            f"Unable to access the OS keychain service '{service}'."
        ) from error

    if not secret:
        raise ValueError(
            f"No {credential_type} found in the OS keychain for account '{login}'. "
            f"Run this server with --store-credentials {credential_type} to save it."
        )
    return secret


def store_credentials_cli(credential_type: str) -> None:
    """Securely prompt for and store a vSphere credential in the OS keychain."""
    login = VCENTER_LOGIN or input("vSphere username: ").strip()
    service = VCENTER_CREDENTIAL_SERVICE

    if not login:
        sys.stderr.write("A vSphere login is required to store credentials.\n")
        raise SystemExit(1)

    if not sys.stdin.isatty():
        sys.stderr.write("Credential storage must be run from an interactive terminal.\n")
        raise SystemExit(1)

    secret = getpass.getpass("vSphere password: ")
    if not secret:
        sys.stderr.write("A non-empty credential is required.\n")
        raise SystemExit(1)

    try:
        keyring.set_password(service, login, secret)
    except keyring.errors.KeyringError as error:
        sys.stderr.write(f"Failed to store vSphere credentials: {error}\n")
        raise SystemExit(1) from error

    print(
        f"Stored {credential_type} in the OS keychain "
        f"(service='{service}', account='{login}')."
    )


def _build_ssl_context() -> ssl.SSLContext:
    if not VCENTER_VERIFY_SSL:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    return ssl.create_default_context(cafile=VCENTER_CA_BUNDLE or None)


def _disconnect(si: vim.ServiceInstance) -> None:
    try:
        Disconnect(si)
    except Exception:
        pass


def get_service_instance() -> vim.ServiceInstance:
    """Get or create a singleton vSphere session (vCenter or ESXi)."""
    global _service_instance
    with _service_instance_lock:
        if _service_instance is None:
            if not VCENTER_HOST:
                raise ValueError("Missing required environment variable: VCENTER_HOST")
            password = _get_keychain_secret(
                VCENTER_CREDENTIAL_SERVICE,
                VCENTER_LOGIN,
                "password",
            )
            _service_instance = SmartConnect(
                host=VCENTER_HOST,
                user=VCENTER_LOGIN,
                pwd=password,
                port=VCENTER_PORT,
                sslContext=_build_ssl_context(),
            )
            atexit.register(_disconnect, _service_instance)
        return _service_instance


def _reset_service_instance(si: vim.ServiceInstance) -> None:
    global _service_instance
    with _service_instance_lock:
        if _service_instance is si:
            _service_instance = None


async def _run(func: Callable[[vim.ServiceInstance], Any]) -> Any:
    """Run a blocking pyVmomi call in a worker thread, re-login once on an expired session."""
    def call() -> Any:
        si = get_service_instance()
        try:
            return func(si)
        except vim.fault.NotAuthenticated:
            _reset_service_instance(si)
            return func(get_service_instance())

    return await asyncio.to_thread(call)


def _require_write() -> None:
    if not VCENTER_WRITE_ENABLED:
        raise PermissionError(
            "Write operations are disabled. Set VCENTER_WRITE_ENABLED=true in the "
            "MCP server environment to allow them."
        )


def _handle_api_error(e: Exception) -> str:
    """Format API errors consistently."""
    if isinstance(e, vim.fault.InvalidLogin):
        return (
            "Error: Authentication failed. Check VCENTER_LOGIN and the password "
            "stored in the OS keychain."
        )
    elif isinstance(e, vim.fault.NoPermission):
        privilege = getattr(e, "privilegeId", None)
        return f"Error: Permission denied. Missing vSphere privilege: {privilege or 'unknown'}"
    elif isinstance(e, vmodl.MethodFault):
        return f"Error: vSphere API fault {type(e).__name__}: {e.msg}"
    elif isinstance(e, ssl.SSLError):
        return (
            f"Error: SSL verification failed ({e}). Set VCENTER_CA_BUNDLE to your CA "
            "certificate, or VCENTER_VERIFY_SSL=false for self-signed certificates."
        )
    elif isinstance(e, (ValueError, PermissionError, TimeoutError)):
        return f"Error: {str(e)}"
    elif isinstance(e, (ConnectionError, OSError)):
        return f"Error: Unable to connect to {VCENTER_HOST}:{VCENTER_PORT} - {e}"
    return f"Error: Unexpected error occurred: {type(e).__name__} - {str(e)}"


def _error(e: Exception) -> str:
    return json.dumps({"success": False, "error": _handle_api_error(e)}, indent=2)


def _to_json(result: dict) -> str:
    return json.dumps(result, indent=2, default=str)


# ---------------------------------------------------------------------------
# Inventory helpers
# ---------------------------------------------------------------------------

def _collect(si: vim.ServiceInstance, vimtype: type, properties: List[str]) -> List[tuple]:
    """Fetch selected properties of all objects of a type with the PropertyCollector.

    Returns a list of (managed_object, {property_path: value}) tuples. Properties
    that are unset on an object are missing from its dict.
    """
    content = si.content
    view = content.viewManager.CreateContainerView(content.rootFolder, [vimtype], True)
    try:
        traversal = vmodl.query.PropertyCollector.TraversalSpec(
            name="traverseEntities", path="view", skip=False, type=vim.view.ContainerView
        )
        object_spec = vmodl.query.PropertyCollector.ObjectSpec(
            obj=view, skip=True, selectSet=[traversal]
        )
        property_spec = vmodl.query.PropertyCollector.PropertySpec(
            type=vimtype, pathSet=properties, all=False
        )
        filter_spec = vmodl.query.PropertyCollector.FilterSpec(
            objectSet=[object_spec], propSet=[property_spec]
        )
        collector = content.propertyCollector
        result = collector.RetrievePropertiesEx(
            [filter_spec], vmodl.query.PropertyCollector.RetrieveOptions()
        )
        objects = []
        while result:
            for obj_content in result.objects:
                objects.append(
                    (obj_content.obj, {p.name: p.val for p in obj_content.propSet or []})
                )
            if not result.token:
                break
            result = collector.ContinueRetrievePropertiesEx(result.token)
        return objects
    finally:
        view.Destroy()


def _find_entity(si: vim.ServiceInstance, vimtype: type, name_or_id: str, label: str):
    """Resolve an inventory object by exact name or managed object ID (e.g. 'vm-123')."""
    matches = [
        obj for obj, props in _collect(si, vimtype, ["name"])
        if obj._moId == name_or_id or props.get("name") == name_or_id
    ]
    if not matches:
        raise ValueError(f"{label} '{name_or_id}' not found.")
    if len(matches) > 1:
        ids = ", ".join(obj._moId for obj in matches)
        raise ValueError(
            f"Multiple {label}s are named '{name_or_id}' ({ids}). Use the managed object ID instead."
        )
    return matches[0]


def _cluster_name(compute_resource) -> Optional[str]:
    if isinstance(compute_resource, vim.ClusterComputeResource):
        return compute_resource.name
    return None


def _datacenter_name(entity) -> Optional[str]:
    parent = entity.parent
    while parent is not None and not isinstance(parent, vim.Datacenter):
        parent = parent.parent
    return parent.name if parent is not None else None


def _folder_path(entity) -> str:
    """Return 'Datacenter/folder/subfolder' for an inventory object."""
    parts = []
    parent = entity.parent
    while parent is not None:
        if isinstance(parent, vim.Datacenter):
            parts.append(parent.name)
            break
        if not (isinstance(parent, vim.Folder) and parent.parent is not None
                and isinstance(parent.parent, vim.Datacenter)):
            parts.append(parent.name)
        parent = parent.parent
    return "/".join(reversed(parts))


def _gb(value_bytes: Optional[int]) -> Optional[float]:
    return round(value_bytes / 1024 ** 3, 2) if value_bytes is not None else None


def _wait_for_task(task: vim.Task, timeout_seconds: int) -> dict:
    """Poll a vSphere task until it finishes or the timeout elapses."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        info = task.info
        if info.state == vim.TaskInfo.State.success:
            return {"task_id": task._moId, "state": "success"}
        if info.state == vim.TaskInfo.State.error:
            message = info.error.msg if info.error else "Task failed"
            raise RuntimeError(f"Task {task._moId} failed: {message}")
        if time.monotonic() >= deadline:
            return {
                "task_id": task._moId,
                "state": str(info.state),
                "progress": info.progress,
                "note": f"Task still running after {timeout_seconds}s; check vmware_list_recent_tasks.",
            }
        time.sleep(1)


def _flatten_snapshots(snapshot_list, current_moid: Optional[str], parent_path: str = "",
                       depth: int = 0) -> List[dict]:
    snapshots = []
    for snapshot in snapshot_list or []:
        path = f"{parent_path} > {snapshot.name}" if parent_path else snapshot.name
        snapshots.append({
            "id": snapshot.id,
            "name": snapshot.name,
            "description": snapshot.description,
            "created": snapshot.createTime,
            "state": str(snapshot.state),
            "quiesced": snapshot.quiesced,
            "path": path,
            "depth": depth,
            "is_current": snapshot.snapshot._moId == current_moid,
            "_ref": snapshot.snapshot,
        })
        snapshots.extend(
            _flatten_snapshots(snapshot.childSnapshotList, current_moid, path, depth + 1)
        )
    return snapshots


def _vm_snapshots(vm: vim.VirtualMachine) -> List[dict]:
    snapshot_info = getattr(vm, "snapshot", None)
    if snapshot_info is None:
        return []
    current = snapshot_info.currentSnapshot._moId if snapshot_info.currentSnapshot else None
    return _flatten_snapshots(snapshot_info.rootSnapshotList, current)


def _public_snapshot(snapshot: dict) -> dict:
    return {k: v for k, v in snapshot.items() if not k.startswith("_")}


def _find_snapshot(vm: vim.VirtualMachine, name_or_id: str) -> dict:
    snapshots = _vm_snapshots(vm)
    matches = [
        s for s in snapshots
        if s["name"] == name_or_id or str(s["id"]) == name_or_id
    ]
    if not matches:
        raise ValueError(f"Snapshot '{name_or_id}' not found on VM '{vm.name}'.")
    if len(matches) > 1:
        ids = ", ".join(str(s["id"]) for s in matches)
        raise ValueError(
            f"Multiple snapshots are named '{name_or_id}' (ids {ids}). Use the snapshot id instead."
        )
    return matches[0]


# ---------------------------------------------------------------------------
# Input models
# ---------------------------------------------------------------------------

class ListVmsInput(BaseModel):
    """Input for listing virtual machines."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    search: Optional[str] = Field(
        default=None,
        description="Case-insensitive text matched against VM name, guest hostname and IP address"
    )
    power_state: Optional[Literal["poweredOn", "poweredOff", "suspended"]] = Field(
        default=None,
        description="Filter by power state"
    )
    host: Optional[str] = Field(
        default=None,
        description="Only VMs running on this ESXi host (exact name, case-insensitive)"
    )
    cluster: Optional[str] = Field(
        default=None,
        description="Only VMs in this cluster (exact name, case-insensitive)"
    )
    include_templates: bool = Field(
        default=True,
        description="Include VM templates in the result"
    )
    limit: int = Field(default=100, ge=1, le=1000, description="Maximum number of VMs to return")
    offset: int = Field(default=0, ge=0, description="Number of VMs to skip (pagination)")


class ListFolderInput(BaseModel):
    """Input for listing the content of an inventory folder."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    folder: str = Field(
        ...,
        description=(
            "Folder managed object ID (e.g. 'group-v123'), full path as shown in "
            "vmware_get_vm placement.folder (e.g. 'Cloud-VSHosting/horizon.notino.com/App Pools/pool01') "
            "or a folder name if it is unique"
        ),
        min_length=1
    )
    recursive: bool = Field(
        default=False,
        description="Also list VMs and folders in all subfolders"
    )
    include_disks: bool = Field(
        default=False,
        description="Include virtual disks (label, capacity, file) and guest disk usage for each VM"
    )
    limit: int = Field(default=500, ge=1, le=5000, description="Maximum number of VMs to return")


class VmRefInput(BaseModel):
    """Input identifying a single virtual machine."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    vm: str = Field(
        ...,
        description="VM name (exact) or managed object ID (e.g. 'vm-1234')",
        min_length=1
    )


class NameFilterInput(BaseModel):
    """Input for listing inventory objects by name."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    name_contains: Optional[str] = Field(
        default=None,
        description="Case-insensitive substring filter on the object name"
    )
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of objects to return")


class ListSnapshotsInput(BaseModel):
    """Input for listing snapshots."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    vm: Optional[str] = Field(
        default=None,
        description="VM name or managed object ID; omit to list snapshots of all VMs"
    )
    older_than_days: Optional[int] = Field(
        default=None,
        ge=0,
        description="Only snapshots older than this many days"
    )
    limit: int = Field(default=200, ge=1, le=2000, description="Maximum number of snapshots to return")


class EventsInput(BaseModel):
    """Input for querying vSphere events."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    entity_type: Optional[Literal["vm", "host", "cluster", "datacenter", "datastore"]] = Field(
        default=None,
        description="Type of the entity to filter events on (requires entity)"
    )
    entity: Optional[str] = Field(
        default=None,
        description="Entity name or managed object ID; events of child objects are included"
    )
    hours: int = Field(default=24, ge=1, le=24 * 90, description="How many hours back to look")
    max_events: int = Field(default=50, ge=1, le=1000, description="Maximum number of events to return")


class TasksInput(BaseModel):
    """Input for listing recent tasks."""
    model_config = ConfigDict(extra='forbid')

    limit: int = Field(default=50, ge=1, le=500, description="Maximum number of tasks to return")


class VmPowerInput(BaseModel):
    """Input for VM power operations."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    vm: str = Field(..., description="VM name (exact) or managed object ID", min_length=1)
    action: Literal[
        "power_on", "power_off", "reset", "suspend", "shutdown_guest", "reboot_guest"
    ] = Field(
        ...,
        description=(
            "power_on/power_off/reset/suspend act on the virtual hardware; "
            "shutdown_guest/reboot_guest ask the guest OS via VMware Tools"
        )
    )
    wait_timeout_seconds: int = Field(
        default=120, ge=0, le=3600,
        description="How long to wait for the task to finish"
    )


class CreateSnapshotInput(BaseModel):
    """Input for creating a VM snapshot."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    vm: str = Field(..., description="VM name (exact) or managed object ID", min_length=1)
    name: str = Field(..., description="Snapshot name", min_length=1, max_length=255)
    description: str = Field(default="", description="Snapshot description")
    memory: bool = Field(default=False, description="Include the VM memory in the snapshot")
    quiesce: bool = Field(
        default=False,
        description="Quiesce the guest file system (requires VMware Tools)"
    )
    wait_timeout_seconds: int = Field(default=600, ge=0, le=7200)


class SnapshotRefInput(BaseModel):
    """Input identifying a snapshot of a VM."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    vm: str = Field(..., description="VM name (exact) or managed object ID", min_length=1)
    snapshot: str = Field(..., description="Snapshot name or numeric snapshot id", min_length=1)
    wait_timeout_seconds: int = Field(default=600, ge=0, le=7200)


class DeleteSnapshotInput(SnapshotRefInput):
    """Input for deleting a snapshot."""
    remove_children: bool = Field(
        default=False,
        description="Also delete all child snapshots of this snapshot"
    )


class ExtendDiskInput(BaseModel):
    """Input for growing a virtual disk."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    vm: str = Field(..., description="VM name (exact) or managed object ID", min_length=1)
    disk: Optional[str] = Field(
        default=None,
        description=(
            "Disk label as shown by vmware_get_vm (e.g. 'Hard disk 2'). "
            "Optional when the VM has exactly one disk."
        )
    )
    new_size_gb: Optional[float] = Field(
        default=None, gt=0,
        description="Target disk size in GB (must be larger than the current size)"
    )
    add_gb: Optional[float] = Field(
        default=None, gt=0,
        description="Grow the disk by this many GB (alternative to new_size_gb)"
    )
    wait_timeout_seconds: int = Field(default=600, ge=0, le=7200)


class HostMaintenanceInput(BaseModel):
    """Input for host maintenance mode."""
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    host: str = Field(..., description="ESXi host name (exact) or managed object ID", min_length=1)
    action: Literal["enter", "exit"] = Field(..., description="Enter or exit maintenance mode")
    evacuate_powered_off_vms: bool = Field(
        default=False,
        description="When entering, also migrate powered-off VMs (requires DRS)"
    )
    wait_timeout_seconds: int = Field(default=900, ge=0, le=7200)


# ---------------------------------------------------------------------------
# Read tools
# ---------------------------------------------------------------------------

@mcp.tool(
    name="vmware_get_about",
    annotations={
        "title": "Get vSphere Connection Info",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def get_about() -> str:
    """Show which vCenter/ESXi the server is connected to, its version and the session user.

    Returns:
        str: JSON with product name, version, build, API type (VirtualCenter or HostAgent),
             connected user, datacenters and whether write operations are enabled.
    """
    try:
        def work(si):
            about = si.content.about
            session = si.content.sessionManager.currentSession
            datacenters = [props.get("name") for _, props in _collect(si, vim.Datacenter, ["name"])]
            return {
                "success": True,
                "host": VCENTER_HOST,
                "product": about.fullName,
                "version": about.version,
                "build": about.build,
                "api_type": about.apiType,
                "user": session.userName if session else VCENTER_LOGIN,
                "datacenters": sorted(datacenters),
                "write_enabled": VCENTER_WRITE_ENABLED,
            }
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_vms",
    annotations={
        "title": "List Virtual Machines",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_vms(params: ListVmsInput) -> str:
    """List virtual machines with optional filtering by text, power state, host or cluster.

    Args:
        params (ListVmsInput): Filter parameters containing:
            - search (Optional[str]): Text matched against name, guest hostname and IP
            - power_state (Optional[str]): poweredOn, poweredOff or suspended
            - host (Optional[str]): ESXi host name
            - cluster (Optional[str]): Cluster name
            - include_templates (bool): Include templates (default True)
            - limit / offset (int): Pagination

    Returns:
        str: JSON with total count and a list of VMs (id, name, power state, guest OS,
             CPU, memory, IP, hostname, host, cluster, template flag).
    """
    try:
        def work(si):
            hosts = {
                obj._moId: props for obj, props in _collect(si, vim.HostSystem, ["name", "parent"])
            }
            vms = _collect(si, vim.VirtualMachine, [
                "name",
                "runtime.powerState",
                "runtime.host",
                "config.template",
                "config.guestFullName",
                "summary.config.numCpu",
                "summary.config.memorySizeMB",
                "guest.ipAddress",
                "guest.hostName",
                "guest.toolsRunningStatus",
            ])
            search = params.search.lower() if params.search else None
            rows = []
            for obj, props in vms:
                host_ref = props.get("runtime.host")
                host_props = hosts.get(host_ref._moId, {}) if host_ref else {}
                host_name = host_props.get("name")
                cluster_name = _cluster_name(host_props.get("parent"))
                row = {
                    "id": obj._moId,
                    "name": props.get("name"),
                    "power_state": str(props.get("runtime.powerState")),
                    "template": bool(props.get("config.template")),
                    "guest_os": props.get("config.guestFullName"),
                    "cpu": props.get("summary.config.numCpu"),
                    "memory_mb": props.get("summary.config.memorySizeMB"),
                    "ip_address": props.get("guest.ipAddress"),
                    "guest_hostname": props.get("guest.hostName"),
                    "tools_running": props.get("guest.toolsRunningStatus"),
                    "host": host_name,
                    "cluster": cluster_name,
                }
                if not params.include_templates and row["template"]:
                    continue
                if params.power_state and row["power_state"] != params.power_state:
                    continue
                if params.host and (host_name or "").lower() != params.host.lower():
                    continue
                if params.cluster and (cluster_name or "").lower() != params.cluster.lower():
                    continue
                if search and not any(
                    search in (value or "").lower()
                    for value in (row["name"], row["guest_hostname"], row["ip_address"])
                ):
                    continue
                rows.append(row)

            rows.sort(key=lambda r: (r["name"] or "").lower())
            page = rows[params.offset:params.offset + params.limit]
            return {
                "success": True,
                "total": len(rows),
                "count": len(page),
                "offset": params.offset,
                "vms": page,
            }
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


def _folder_paths(si: vim.ServiceInstance) -> dict:
    """Map folder moId -> (folder, path, parent moId) using two bulk property queries.

    Paths match _folder_path(): the hidden top-level datacenter folders ('vm', 'host',
    'datastore', 'network') are shown as the datacenter name itself.
    """
    datacenters = {obj._moId: props for obj, props in _collect(si, vim.Datacenter, ["name", "parent"])}
    folders = {obj._moId: (obj, props) for obj, props in _collect(si, vim.Folder, ["name", "parent"])}
    cache: dict = {}

    def path_of(moid: str) -> str:
        if moid in cache:
            return cache[moid]
        obj, props = folders[moid]
        parent = props.get("parent")
        if parent is None:
            path = ""  # root folder
        elif isinstance(parent, vim.Datacenter):
            path = datacenters.get(parent._moId, {}).get("name", parent._moId)
        elif isinstance(parent, vim.Folder) and parent._moId in folders:
            base = path_of(parent._moId)
            path = f"{base}/{props.get('name')}" if base else props.get("name")
        else:
            path = props.get("name")
        cache[moid] = path
        return path

    result = {}
    for moid, (obj, props) in folders.items():
        parent = props.get("parent")
        result[moid] = {
            "obj": obj,
            "name": props.get("name"),
            "path": path_of(moid),
            "parent": parent._moId if isinstance(parent, vim.Folder) else None,
            "top_level": isinstance(parent, vim.Datacenter),
        }
    return result


def _resolve_folder(folders: dict, ref: str) -> str:
    """Resolve a folder reference (moId, full path or unique name) to its moId."""
    if ref in folders:
        return ref
    wanted = ref.strip("/").lower()
    by_path = [m for m, f in folders.items() if (f["path"] or "").lower() == wanted]
    # A top-level 'vm' folder and the datacenter share a path; prefer the VM folder.
    if len(by_path) > 1:
        vm_folders = [m for m in by_path if isinstance(folders[m]["obj"], vim.Folder)
                      and "VirtualMachine" in (folders[m]["obj"].childType or [])]
        by_path = vm_folders or by_path
    if len(by_path) == 1:
        return by_path[0]
    by_name = [m for m, f in folders.items()
               if not f["top_level"] and (f["name"] or "").lower() == wanted]
    if len(by_name) == 1:
        return by_name[0]
    candidates = by_path or by_name
    if candidates:
        listing = "; ".join(f"{m} = {folders[m]['path']}" for m in candidates)
        raise ValueError(f"Folder '{ref}' is ambiguous: {listing}. Use the ID or full path.")
    raise ValueError(f"Folder '{ref}' not found.")


def _vm_disks(vm: vim.VirtualMachine) -> List[dict]:
    disks = []
    for device in (vm.config.hardware.device if vm.config else []) or []:
        if isinstance(device, vim.vm.device.VirtualDisk):
            backing = device.backing
            disks.append({
                "label": device.deviceInfo.label if device.deviceInfo else None,
                "capacity_gb": _gb(device.capacityInBytes),
                "file": getattr(backing, "fileName", None),
                "thin_provisioned": getattr(backing, "thinProvisioned", None),
            })
    return disks


@mcp.tool(
    name="vmware_list_folder",
    annotations={
        "title": "List Folder Content",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_folder(params: ListFolderInput) -> str:
    """List subfolders and virtual machines in an inventory folder.

    Args:
        params (ListFolderInput): Parameters containing:
            - folder (str): Folder ID, full path or unique folder name
            - recursive (bool): Include content of all subfolders (default False)
            - include_disks (bool): Add virtual disks and guest disk usage per VM
            - limit (int): Maximum number of VMs to return

    Returns:
        str: JSON with the resolved folder (id, path), its subfolders (id, name, path)
             and VMs (id, name, folder path, power state, guest OS, CPU, memory, IP,
             hostname, host, cluster, template flag, optionally disks).
    """
    try:
        def work(si):
            folders = _folder_paths(si)
            root_id = _resolve_folder(folders, params.folder)

            # Collect the folder itself plus (optionally) all descendants.
            children: dict = {}
            for moid, f in folders.items():
                if f["parent"]:
                    children.setdefault(f["parent"], []).append(moid)
            scope = {root_id}
            subfolders = list(children.get(root_id, []))
            if params.recursive:
                stack = list(subfolders)
                subfolders = []
                while stack:
                    moid = stack.pop()
                    subfolders.append(moid)
                    stack.extend(children.get(moid, []))
            scope.update(subfolders if params.recursive else [])

            hosts = {
                obj._moId: props for obj, props in _collect(si, vim.HostSystem, ["name", "parent"])
            }
            vm_props = [
                "name", "parent",
                "runtime.powerState", "runtime.host",
                "config.template", "config.guestFullName",
                "summary.config.numCpu", "summary.config.memorySizeMB",
                "guest.ipAddress", "guest.hostName",
            ]
            if params.include_disks:
                vm_props.append("guest.disk")
            rows = []
            for obj, props in _collect(si, vim.VirtualMachine, vm_props):
                parent = props.get("parent")
                if parent is None or parent._moId not in scope:
                    continue
                host_ref = props.get("runtime.host")
                host_props = hosts.get(host_ref._moId, {}) if host_ref else {}
                row = {
                    "id": obj._moId,
                    "name": props.get("name"),
                    "folder": folders[parent._moId]["path"],
                    "power_state": str(props.get("runtime.powerState")),
                    "template": bool(props.get("config.template")),
                    "guest_os": props.get("config.guestFullName"),
                    "cpu": props.get("summary.config.numCpu"),
                    "memory_mb": props.get("summary.config.memorySizeMB"),
                    "ip_address": props.get("guest.ipAddress"),
                    "guest_hostname": props.get("guest.hostName"),
                    "host": host_props.get("name"),
                    "cluster": _cluster_name(host_props.get("parent")),
                }
                if params.include_disks:
                    row["_obj"] = obj
                    row["guest_disks"] = [
                        {
                            "path": d.diskPath,
                            "capacity_gb": _gb(d.capacity),
                            "free_gb": _gb(d.freeSpace),
                        }
                        for d in props.get("guest.disk") or []
                    ]
                rows.append(row)

            rows.sort(key=lambda r: ((r["folder"] or "").lower(), (r["name"] or "").lower()))
            page = rows[:params.limit]
            for row in page:
                obj = row.pop("_obj", None)
                if obj is not None:
                    row["disks"] = _vm_disks(obj)
            for row in rows[params.limit:]:
                row.pop("_obj", None)

            return {
                "success": True,
                "folder": {"id": root_id, "path": folders[root_id]["path"]},
                "recursive": params.recursive,
                "subfolders": sorted(
                    ({"id": m, "name": folders[m]["name"], "path": folders[m]["path"]}
                     for m in subfolders),
                    key=lambda f: (f["path"] or "").lower(),
                ),
                "total_vms": len(rows),
                "count": len(page),
                "vms": page,
            }
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_get_vm",
    annotations={
        "title": "Get Virtual Machine Details",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def get_vm(params: VmRefInput) -> str:
    """Get full details of a single virtual machine.

    Args:
        params (VmRefInput): VM name or managed object ID

    Returns:
        str: JSON with hardware (CPU, memory, disks, NICs), guest info (OS, hostname,
             IP addresses, guest disks, VMware Tools), placement (host, cluster,
             resource pool, folder, datastores), runtime and snapshot summary.
    """
    try:
        def work(si):
            vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
            config = getattr(vm, "config", None)
            runtime = vm.runtime
            guest = vm.guest
            summary = vm.summary
            host = runtime.host

            networks = {}
            for network in vm.network:
                networks[network._moId] = network.name
                if isinstance(network, vim.dvs.DistributedVirtualPortgroup):
                    networks[network.key] = network.name

            disks, nics = [], []
            for device in (config.hardware.device if config else []):
                if isinstance(device, vim.vm.device.VirtualDisk):
                    backing = device.backing
                    disks.append({
                        "label": device.deviceInfo.label if device.deviceInfo else None,
                        "capacity_gb": _gb(device.capacityInBytes or device.capacityInKB * 1024),
                        "file": getattr(backing, "fileName", None),
                        "datastore": backing.datastore.name if getattr(backing, "datastore", None) else None,
                        "thin_provisioned": getattr(backing, "thinProvisioned", None),
                        "disk_mode": getattr(backing, "diskMode", None),
                    })
                elif isinstance(device, vim.vm.device.VirtualEthernetCard):
                    backing = device.backing
                    if isinstance(backing, vim.vm.device.VirtualEthernetCard.DistributedVirtualPortBackingInfo):
                        network_name = networks.get(backing.port.portgroupKey)
                    elif isinstance(backing, vim.vm.device.VirtualEthernetCard.NetworkBackingInfo):
                        network_name = backing.deviceName
                    else:
                        network_name = None
                    nics.append({
                        "label": device.deviceInfo.label if device.deviceInfo else None,
                        "type": type(device).__name__.split(".")[-1],
                        "mac_address": device.macAddress,
                        "network": network_name,
                        "connected": device.connectable.connected if device.connectable else None,
                        "start_connected": device.connectable.startConnected if device.connectable else None,
                    })

            snapshots = _vm_snapshots(vm)
            current_snapshot = next((s for s in snapshots if s["is_current"]), None)

            result = {
                "success": True,
                "id": vm._moId,
                "name": vm.name,
                "power_state": str(runtime.powerState),
                "overall_status": str(vm.overallStatus),
                "template": config.template if config else None,
                "annotation": config.annotation if config else None,
                "guest_os": config.guestFullName if config else None,
                "guest_id": config.guestId if config else None,
                "hardware_version": config.version if config else None,
                "instance_uuid": config.instanceUuid if config else None,
                "bios_uuid": config.uuid if config else None,
                "cpu": config.hardware.numCPU if config else None,
                "cores_per_socket": config.hardware.numCoresPerSocket if config else None,
                "memory_mb": config.hardware.memoryMB if config else None,
                "disks": disks,
                "nics": nics,
                "guest": {
                    "hostname": guest.hostName,
                    "ip_address": guest.ipAddress,
                    "os": guest.guestFullName,
                    "tools_status": str(guest.toolsStatus) if guest.toolsStatus else None,
                    "tools_running": guest.toolsRunningStatus,
                    "tools_version": guest.toolsVersion,
                    "interfaces": [
                        {
                            "network": nic.network,
                            "mac_address": nic.macAddress,
                            "ip_addresses": list(nic.ipAddress or []),
                            "connected": nic.connected,
                        }
                        for nic in guest.net or []
                    ],
                    "disks": [
                        {
                            "path": disk.diskPath,
                            "capacity_gb": _gb(disk.capacity),
                            "free_gb": _gb(disk.freeSpace),
                        }
                        for disk in guest.disk or []
                    ],
                },
                "placement": {
                    "host": host.name if host else None,
                    "cluster": _cluster_name(host.parent) if host else None,
                    "datacenter": _datacenter_name(vm),
                    "folder": _folder_path(vm),
                    "resource_pool": getattr(vm, "resourcePool", None) and vm.resourcePool.name,
                    "datastores": [ds.name for ds in vm.datastore],
                },
                "runtime": {
                    "boot_time": runtime.bootTime,
                    "uptime_seconds": summary.quickStats.uptimeSeconds,
                    "cpu_usage_mhz": summary.quickStats.overallCpuUsage,
                    "guest_memory_usage_mb": summary.quickStats.guestMemoryUsage,
                    "storage_committed_gb": _gb(summary.storage.committed) if summary.storage else None,
                    "storage_uncommitted_gb": _gb(summary.storage.uncommitted) if summary.storage else None,
                },
                "snapshots": {
                    "count": len(snapshots),
                    "current": current_snapshot["name"] if current_snapshot else None,
                },
            }
            return result
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_hosts",
    annotations={
        "title": "List ESXi Hosts",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_hosts(params: NameFilterInput) -> str:
    """List ESXi hosts with state, version and resource usage.

    Args:
        params (NameFilterInput): Optional name filter and limit

    Returns:
        str: JSON list of hosts (id, name, cluster, connection/power state,
             maintenance mode, version, CPU and memory capacity/usage, VM count).
    """
    try:
        def work(si):
            hosts = _collect(si, vim.HostSystem, [
                "name",
                "parent",
                "vm",
                "runtime.connectionState",
                "runtime.powerState",
                "runtime.inMaintenanceMode",
                "summary.config.product.fullName",
                "summary.hardware",
                "summary.quickStats",
                "overallStatus",
            ])
            rows = []
            for obj, props in hosts:
                name = props.get("name") or ""
                if params.name_contains and params.name_contains.lower() not in name.lower():
                    continue
                hardware = props.get("summary.hardware")
                stats = props.get("summary.quickStats")
                cpu_total = hardware.cpuMhz * hardware.numCpuCores if hardware else None
                memory_total_mb = hardware.memorySize // 1024 ** 2 if hardware else None
                rows.append({
                    "id": obj._moId,
                    "name": name,
                    "cluster": _cluster_name(props.get("parent")),
                    "connection_state": str(props.get("runtime.connectionState")),
                    "power_state": str(props.get("runtime.powerState")),
                    "maintenance_mode": props.get("runtime.inMaintenanceMode"),
                    "overall_status": str(props.get("overallStatus")),
                    "version": props.get("summary.config.product.fullName"),
                    "model": f"{hardware.vendor} {hardware.model}" if hardware else None,
                    "cpu_cores": hardware.numCpuCores if hardware else None,
                    "cpu_total_mhz": cpu_total,
                    "cpu_usage_mhz": stats.overallCpuUsage if stats else None,
                    "memory_total_mb": memory_total_mb,
                    "memory_usage_mb": stats.overallMemoryUsage if stats else None,
                    "vm_count": len(props.get("vm") or []),
                })
            rows.sort(key=lambda r: r["name"].lower())
            return {"success": True, "count": len(rows[:params.limit]), "total": len(rows),
                    "hosts": rows[:params.limit]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_clusters",
    annotations={
        "title": "List Clusters",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_clusters(params: NameFilterInput) -> str:
    """List vSphere clusters with capacity and DRS/HA settings.

    Args:
        params (NameFilterInput): Optional name filter and limit

    Returns:
        str: JSON list of clusters (id, name, datacenter, host counts, CPU/memory
             capacity, DRS and HA enabled flags).
    """
    try:
        def work(si):
            clusters = _collect(si, vim.ClusterComputeResource, [
                "name", "summary", "configurationEx", "overallStatus",
            ])
            rows = []
            for obj, props in clusters:
                name = props.get("name") or ""
                if params.name_contains and params.name_contains.lower() not in name.lower():
                    continue
                summary = props.get("summary")
                configuration = props.get("configurationEx")
                rows.append({
                    "id": obj._moId,
                    "name": name,
                    "datacenter": _datacenter_name(obj),
                    "overall_status": str(props.get("overallStatus")),
                    "hosts": summary.numHosts if summary else None,
                    "effective_hosts": summary.numEffectiveHosts if summary else None,
                    "cpu_cores": summary.numCpuCores if summary else None,
                    "cpu_total_mhz": summary.totalCpu if summary else None,
                    "memory_total_gb": _gb(summary.totalMemory) if summary else None,
                    "drs_enabled": configuration.drsConfig.enabled if configuration else None,
                    "ha_enabled": configuration.dasConfig.enabled if configuration else None,
                })
            rows.sort(key=lambda r: r["name"].lower())
            return {"success": True, "count": len(rows[:params.limit]), "total": len(rows),
                    "clusters": rows[:params.limit]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_datastores",
    annotations={
        "title": "List Datastores",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_datastores(params: NameFilterInput) -> str:
    """List datastores with capacity and free space.

    Args:
        params (NameFilterInput): Optional name filter and limit

    Returns:
        str: JSON list of datastores (id, name, type, capacity, free space,
             used percent, accessibility, maintenance mode, host and VM counts),
             sorted by used percent descending.
    """
    try:
        def work(si):
            datastores = _collect(si, vim.Datastore, ["name", "summary", "host", "vm"])
            rows = []
            for obj, props in datastores:
                name = props.get("name") or ""
                if params.name_contains and params.name_contains.lower() not in name.lower():
                    continue
                summary = props.get("summary")
                capacity = summary.capacity if summary else None
                free = summary.freeSpace if summary else None
                rows.append({
                    "id": obj._moId,
                    "name": name,
                    "type": summary.type if summary else None,
                    "capacity_gb": _gb(capacity),
                    "free_gb": _gb(free),
                    "used_percent": round((capacity - free) / capacity * 100, 1) if capacity else None,
                    "accessible": summary.accessible if summary else None,
                    "maintenance_mode": summary.maintenanceMode if summary else None,
                    "hosts": len(props.get("host") or []),
                    "vms": len(props.get("vm") or []),
                })
            rows.sort(key=lambda r: r["used_percent"] or 0, reverse=True)
            return {"success": True, "count": len(rows[:params.limit]), "total": len(rows),
                    "datastores": rows[:params.limit]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_networks",
    annotations={
        "title": "List Networks",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_networks(params: NameFilterInput) -> str:
    """List standard port groups, distributed port groups and opaque networks.

    Args:
        params (NameFilterInput): Optional name filter and limit

    Returns:
        str: JSON list of networks (id, name, type, VLAN for distributed port groups,
             host and VM counts).
    """
    try:
        def work(si):
            vlans = {}
            for obj, props in _collect(si, vim.dvs.DistributedVirtualPortgroup,
                                       ["config.defaultPortConfig"]):
                port_config = props.get("config.defaultPortConfig")
                vlan = getattr(port_config, "vlan", None)
                vlan_id = getattr(vlan, "vlanId", None)
                if isinstance(vlan_id, list):
                    vlan_id = ", ".join(f"{r.start}-{r.end}" for r in vlan_id)
                vlans[obj._moId] = vlan_id

            rows = []
            for obj, props in _collect(si, vim.Network, ["name", "host", "vm"]):
                name = props.get("name") or ""
                if params.name_contains and params.name_contains.lower() not in name.lower():
                    continue
                if isinstance(obj, vim.dvs.DistributedVirtualPortgroup):
                    network_type = "distributed_portgroup"
                elif isinstance(obj, vim.OpaqueNetwork):
                    network_type = "opaque"
                else:
                    network_type = "standard"
                rows.append({
                    "id": obj._moId,
                    "name": name,
                    "type": network_type,
                    "vlan": vlans.get(obj._moId),
                    "hosts": len(props.get("host") or []),
                    "vms": len(props.get("vm") or []),
                })
            rows.sort(key=lambda r: r["name"].lower())
            return {"success": True, "count": len(rows[:params.limit]), "total": len(rows),
                    "networks": rows[:params.limit]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_snapshots",
    annotations={
        "title": "List VM Snapshots",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_snapshots(params: ListSnapshotsInput) -> str:
    """List snapshots of one VM or of all VMs, optionally only those older than N days.

    Args:
        params (ListSnapshotsInput): Parameters containing:
            - vm (Optional[str]): VM name or ID; omit for all VMs
            - older_than_days (Optional[int]): Age filter
            - limit (int): Maximum number of snapshots

    Returns:
        str: JSON list of snapshots (vm, id, name, description, created, age_days,
             path in the snapshot tree, is_current), oldest first.
    """
    try:
        def work(si):
            if params.vm:
                vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
                targets = [(vm, vm.name, getattr(vm, "snapshot", None))]
            else:
                targets = [
                    (obj, props.get("name"), props.get("snapshot"))
                    for obj, props in _collect(si, vim.VirtualMachine, ["name", "snapshot"])
                    if props.get("snapshot") is not None
                ]

            now = datetime.now(timezone.utc)
            rows = []
            for vm, vm_name, snapshot_info in targets:
                if snapshot_info is None:
                    continue
                current = snapshot_info.currentSnapshot._moId if snapshot_info.currentSnapshot else None
                for snapshot in _flatten_snapshots(snapshot_info.rootSnapshotList, current):
                    age_days = (now - snapshot["created"]).days
                    if params.older_than_days is not None and age_days < params.older_than_days:
                        continue
                    rows.append({"vm": vm_name, "vm_id": vm._moId, "age_days": age_days,
                                 **_public_snapshot(snapshot)})
            rows.sort(key=lambda r: r["created"])
            return {"success": True, "count": len(rows[:params.limit]), "total": len(rows),
                    "snapshots": rows[:params.limit]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_recent_tasks",
    annotations={
        "title": "List Recent Tasks",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_recent_tasks(params: TasksInput) -> str:
    """List recent vSphere tasks (running and recently finished).

    Args:
        params (TasksInput): limit

    Returns:
        str: JSON list of tasks (id, name, entity, state, progress, user,
             queued/started/completed time, error), newest first.
    """
    try:
        def work(si):
            rows = []
            for task in si.content.taskManager.recentTask:
                try:
                    info = task.info
                except vmodl.fault.ManagedObjectNotFound:
                    continue
                rows.append({
                    "id": task._moId,
                    "name": info.descriptionId,
                    "entity": info.entityName,
                    "state": str(info.state),
                    "progress": info.progress,
                    "user": getattr(info.reason, "userName", None),
                    "queued": info.queueTime,
                    "started": info.startTime,
                    "completed": info.completeTime,
                    "error": info.error.msg if info.error else None,
                })
            rows.sort(key=lambda r: r["queued"], reverse=True)
            return {"success": True, "count": len(rows[:params.limit]), "tasks": rows[:params.limit]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


_ENTITY_TYPES = {
    "vm": (vim.VirtualMachine, "VM"),
    "host": (vim.HostSystem, "Host"),
    "cluster": (vim.ClusterComputeResource, "Cluster"),
    "datacenter": (vim.Datacenter, "Datacenter"),
    "datastore": (vim.Datastore, "Datastore"),
}


@mcp.tool(
    name="vmware_get_events",
    annotations={
        "title": "Get vSphere Events",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def get_events(params: EventsInput) -> str:
    """Query vSphere events, either inventory-wide or for one entity and its children.

    Args:
        params (EventsInput): Parameters containing:
            - entity_type (Optional[str]): vm, host, cluster, datacenter or datastore
            - entity (Optional[str]): Entity name or managed object ID
            - hours (int): Time window in hours (default 24)
            - max_events (int): Maximum number of events (default 50)

    Returns:
        str: JSON list of events (time, type, user, message, vm, host), newest first.
    """
    try:
        if bool(params.entity_type) != bool(params.entity):
            raise ValueError("Provide both entity_type and entity, or neither.")

        def work(si):
            spec = vim.event.EventFilterSpec()
            spec.time = vim.event.EventFilterSpec.ByTime(
                beginTime=datetime.now(timezone.utc) - timedelta(hours=params.hours)
            )
            spec.maxCount = params.max_events
            if params.entity:
                vimtype, label = _ENTITY_TYPES[params.entity_type]
                entity = _find_entity(si, vimtype, params.entity, label)
                spec.entity = vim.event.EventFilterSpec.ByEntity(entity=entity, recursion="all")
            events = si.content.eventManager.QueryEvents(spec) or []
            rows = [
                {
                    "time": event.createdTime,
                    "type": type(event).__name__.split(".")[-1],
                    "user": event.userName or None,
                    "message": event.fullFormattedMessage,
                    "vm": event.vm.name if event.vm else None,
                    "host": event.host.name if event.host else None,
                }
                for event in events
            ]
            rows.sort(key=lambda r: r["time"], reverse=True)
            return {"success": True, "count": len(rows), "events": rows[:params.max_events]}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_list_alarms",
    annotations={
        "title": "List Triggered Alarms",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def list_alarms() -> str:
    """List all currently triggered alarms in the inventory.

    Returns:
        str: JSON list of alarms (alarm name, entity, entity type, status red/yellow,
             triggered time, acknowledged flag), red alarms first.
    """
    try:
        def work(si):
            alarm_names = {}
            rows = []
            for state in getattr(si.content.rootFolder, "triggeredAlarmState", None) or []:
                alarm_id = state.alarm._moId
                if alarm_id not in alarm_names:
                    alarm_names[alarm_id] = state.alarm.info.name
                rows.append({
                    "alarm": alarm_names[alarm_id],
                    "entity": state.entity.name,
                    "entity_type": type(state.entity).__name__.split(".")[-1],
                    "entity_id": state.entity._moId,
                    "status": str(state.overallStatus),
                    "triggered": state.time,
                    "acknowledged": state.acknowledged,
                })
            rows.sort(key=lambda r: (r["status"] != "red", r["triggered"]))
            return {"success": True, "count": len(rows), "alarms": rows}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


# ---------------------------------------------------------------------------
# Write tools (require VCENTER_WRITE_ENABLED=true)
# ---------------------------------------------------------------------------

@mcp.tool(
    name="vmware_vm_power",
    annotations={
        "title": "Change VM Power State",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True
    }
)
async def vm_power(params: VmPowerInput) -> str:
    """Power on, power off, reset or suspend a VM, or shut down / reboot its guest OS.

    Requires VCENTER_WRITE_ENABLED=true. Prefer shutdown_guest / reboot_guest over
    power_off / reset, which act like pulling the power cable.

    Args:
        params (VmPowerInput): Parameters containing:
            - vm (str): VM name or managed object ID
            - action (str): power_on, power_off, reset, suspend, shutdown_guest, reboot_guest
            - wait_timeout_seconds (int): How long to wait for the task

    Returns:
        str: JSON with the previous power state and the task result.
    """
    try:
        _require_write()

        def work(si):
            vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
            before = str(vm.runtime.powerState)
            target = {
                "power_on": "poweredOn",
                "power_off": "poweredOff",
                "suspend": "suspended",
            }.get(params.action)
            if target and before == target:
                return {"success": True, "vm": vm.name, "power_state": before,
                        "message": f"VM is already {before}; nothing to do."}

            result = {"success": True, "vm": vm.name, "vm_id": vm._moId,
                      "action": params.action, "previous_power_state": before}
            if params.action in ("shutdown_guest", "reboot_guest"):
                if vm.guest.toolsRunningStatus != "guestToolsRunning":
                    raise ValueError(
                        f"VMware Tools are not running on '{vm.name}'; "
                        "use power_off or reset instead."
                    )
                if params.action == "shutdown_guest":
                    vm.ShutdownGuest()
                else:
                    vm.RebootGuest()
                result["message"] = "Request sent to the guest OS."
                return result

            task = {
                "power_on": vm.PowerOnVM_Task,
                "power_off": vm.PowerOffVM_Task,
                "reset": vm.ResetVM_Task,
                "suspend": vm.SuspendVM_Task,
            }[params.action]()
            result["task"] = _wait_for_task(task, params.wait_timeout_seconds)
            return result
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_create_snapshot",
    annotations={
        "title": "Create VM Snapshot",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True
    }
)
async def create_snapshot(params: CreateSnapshotInput) -> str:
    """Create a snapshot of a VM. Requires VCENTER_WRITE_ENABLED=true.

    Args:
        params (CreateSnapshotInput): Parameters containing:
            - vm (str): VM name or managed object ID
            - name (str): Snapshot name
            - description (str): Snapshot description
            - memory (bool): Include memory (default False)
            - quiesce (bool): Quiesce guest file system (default False)
            - wait_timeout_seconds (int): How long to wait for the task

    Returns:
        str: JSON with the task result.
    """
    try:
        _require_write()

        def work(si):
            vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
            task = vm.CreateSnapshot_Task(
                name=params.name,
                description=params.description,
                memory=params.memory,
                quiesce=params.quiesce,
            )
            return {"success": True, "vm": vm.name, "snapshot": params.name,
                    "task": _wait_for_task(task, params.wait_timeout_seconds)}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_revert_snapshot",
    annotations={
        "title": "Revert VM to Snapshot",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True
    }
)
async def revert_snapshot(params: SnapshotRefInput) -> str:
    """Revert a VM to a snapshot. All changes since the snapshot are lost.

    Requires VCENTER_WRITE_ENABLED=true.

    Args:
        params (SnapshotRefInput): VM, snapshot name or id, wait timeout

    Returns:
        str: JSON with the task result.
    """
    try:
        _require_write()

        def work(si):
            vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
            snapshot = _find_snapshot(vm, params.snapshot)
            task = snapshot["_ref"].RevertToSnapshot_Task()
            return {"success": True, "vm": vm.name, "snapshot": _public_snapshot(snapshot),
                    "task": _wait_for_task(task, params.wait_timeout_seconds)}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_delete_snapshot",
    annotations={
        "title": "Delete VM Snapshot",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True
    }
)
async def delete_snapshot(params: DeleteSnapshotInput) -> str:
    """Delete a VM snapshot (its changes are consolidated into the parent disk).

    Requires VCENTER_WRITE_ENABLED=true.

    Args:
        params (DeleteSnapshotInput): VM, snapshot name or id, remove_children, wait timeout

    Returns:
        str: JSON with the task result.
    """
    try:
        _require_write()

        def work(si):
            vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
            snapshot = _find_snapshot(vm, params.snapshot)
            task = snapshot["_ref"].RemoveSnapshot_Task(
                removeChildren=params.remove_children, consolidate=True
            )
            return {"success": True, "vm": vm.name, "snapshot": _public_snapshot(snapshot),
                    "removed_children": params.remove_children,
                    "task": _wait_for_task(task, params.wait_timeout_seconds)}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_extend_disk",
    annotations={
        "title": "Extend VM Disk",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True
    }
)
async def extend_disk(params: ExtendDiskInput) -> str:
    """Grow a virtual disk of a VM. Requires VCENTER_WRITE_ENABLED=true.

    Disks can only be enlarged, never shrunk. The VM must have no snapshots, and for
    thick-provisioned disks the datastore needs enough free space. Only the virtual
    disk is resized: the partition, LVM volume and file system inside the guest
    still have to be extended by the guest OS (e.g. growpart, pvresize/lvextend,
    xfs_growfs).

    Args:
        params (ExtendDiskInput): Parameters containing:
            - vm (str): VM name or managed object ID
            - disk (Optional[str]): Disk label (e.g. 'Hard disk 2'); optional if the VM has one disk
            - new_size_gb (Optional[float]): Target size in GB
            - add_gb (Optional[float]): Grow by this many GB (use exactly one of new_size_gb / add_gb)
            - wait_timeout_seconds (int): How long to wait for the task

    Returns:
        str: JSON with the disk, its previous and new size and the task result.
    """
    try:
        _require_write()
        if (params.new_size_gb is None) == (params.add_gb is None):
            raise ValueError("Provide exactly one of new_size_gb or add_gb.")

        def work(si):
            vm = _find_entity(si, vim.VirtualMachine, params.vm, "VM")
            disks = [
                device for device in vm.config.hardware.device
                if isinstance(device, vim.vm.device.VirtualDisk)
            ]
            if not disks:
                raise ValueError(f"VM '{vm.name}' has no virtual disks.")
            if params.disk:
                wanted = params.disk.lower()
                matches = [d for d in disks if d.deviceInfo.label.lower() == wanted]
                if not matches:
                    labels = ", ".join(d.deviceInfo.label for d in disks)
                    raise ValueError(f"Disk '{params.disk}' not found on '{vm.name}'. Available: {labels}.")
                disk = matches[0]
            elif len(disks) == 1:
                disk = disks[0]
            else:
                labels = ", ".join(d.deviceInfo.label for d in disks)
                raise ValueError(f"VM '{vm.name}' has several disks; specify disk. Available: {labels}.")

            current_bytes = disk.capacityInBytes or disk.capacityInKB * 1024
            if params.new_size_gb is not None:
                new_bytes = int(params.new_size_gb * 1024 ** 3)
            else:
                new_bytes = current_bytes + int(params.add_gb * 1024 ** 3)
            label = disk.deviceInfo.label
            if new_bytes <= current_bytes:
                raise ValueError(
                    f"{label} is already {_gb(current_bytes)} GB; the new size must be larger "
                    "(disks cannot be shrunk)."
                )
            if getattr(vm, "snapshot", None) is not None:
                raise ValueError(
                    f"VM '{vm.name}' has snapshots; vSphere cannot extend a disk while snapshots "
                    "exist. Delete or consolidate them first (see vmware_list_snapshots)."
                )
            backing = disk.backing
            datastore = getattr(backing, "datastore", None)
            if datastore is not None and not getattr(backing, "thinProvisioned", False):
                free = datastore.summary.freeSpace
                if free is not None and free < new_bytes - current_bytes:
                    raise ValueError(
                        f"Datastore '{datastore.name}' has only {_gb(free)} GB free; "
                        f"{_gb(new_bytes - current_bytes)} GB are needed for the thick-provisioned disk."
                    )

            disk.capacityInBytes = new_bytes
            disk.capacityInKB = new_bytes // 1024
            device_spec = vim.vm.device.VirtualDeviceSpec(
                operation=vim.vm.device.VirtualDeviceSpec.Operation.edit, device=disk
            )
            task = vm.ReconfigVM_Task(vim.vm.ConfigSpec(deviceChange=[device_spec]))
            return {
                "success": True,
                "vm": vm.name,
                "disk": label,
                "datastore": datastore.name if datastore is not None else None,
                "previous_size_gb": _gb(current_bytes),
                "new_size_gb": _gb(new_bytes),
                "task": _wait_for_task(task, params.wait_timeout_seconds),
                "note": "Only the virtual disk was resized; extend the partition and file system inside the guest OS.",
            }
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


@mcp.tool(
    name="vmware_host_maintenance_mode",
    annotations={
        "title": "Host Maintenance Mode",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": True
    }
)
async def host_maintenance_mode(params: HostMaintenanceInput) -> str:
    """Put an ESXi host into maintenance mode or take it out of it.

    Requires VCENTER_WRITE_ENABLED=true. Entering maintenance mode waits until all
    running VMs are migrated (DRS) or powered off.

    Args:
        params (HostMaintenanceInput): host, action (enter/exit),
            evacuate_powered_off_vms, wait_timeout_seconds

    Returns:
        str: JSON with the task result.
    """
    try:
        _require_write()

        def work(si):
            host = _find_entity(si, vim.HostSystem, params.host, "Host")
            in_maintenance = host.runtime.inMaintenanceMode
            if (params.action == "enter") == in_maintenance:
                state = "in" if in_maintenance else "not in"
                return {"success": True, "host": host.name,
                        "message": f"Host is already {state} maintenance mode; nothing to do."}
            if params.action == "enter":
                task = host.EnterMaintenanceMode_Task(
                    timeout=0, evacuatePoweredOffVms=params.evacuate_powered_off_vms
                )
            else:
                task = host.ExitMaintenanceMode_Task(timeout=0)
            return {"success": True, "host": host.name, "action": params.action,
                    "task": _wait_for_task(task, params.wait_timeout_seconds)}
        return _to_json(await _run(work))
    except Exception as e:
        return _error(e)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--store-credentials",
            choices=("password",),
            required=True,
        )
        args = parser.parse_args()
        store_credentials_cli(args.store_credentials)
        raise SystemExit(0)

    # Run the MCP server
    mcp.run()
