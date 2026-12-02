# VMware vCenter / ESXi MCP Server

MCP (Model Context Protocol) server for VMware vSphere. Enables AI assistants like Claude to inspect and manage a vCenter Server or a standalone ESXi host. It uses the vSphere Web Services API through [pyVmomi](https://github.com/vmware/pyvmomi).

## Features

- List and inspect **virtual machines** — hardware, disks, NICs, guest IPs, guest disk usage, placement and runtime stats
- List **ESXi hosts**, **clusters**, **datastores** and **networks** (incl. distributed port group VLANs)
- List **snapshots** of one VM or the whole inventory, with an age filter (e.g. snapshots older than 7 days)
- Read **recent tasks**, **events** and **triggered alarms**
- **Power operations** on VMs — power on/off, reset, suspend, guest shutdown/reboot *(write mode)*
- **Create, revert and delete snapshots** *(write mode)*
- **Extend virtual disks** by a size increment or to a target size *(write mode)*
- **Host maintenance mode** — enter/exit *(write mode)*
- The password is stored in the **OS keychain**, never in the config file
- Write operations are **disabled by default** (`VCENTER_WRITE_ENABLED=true` to enable)
- The session is reused across calls and re-established automatically when it expires

## Available Tools

### Read-only

#### `vmware_get_about`
Show the connected vCenter/ESXi product, version, build, session user, datacenters and whether write mode is enabled.

#### `vmware_list_vms`
List VMs. Filter by `search` (matches VM name, guest hostname and IP), `power_state`, `host`, `cluster` and `include_templates`. Supports `limit` / `offset` pagination.

#### `vmware_list_folder`
Content of an inventory folder: its subfolders and VMs. The folder is given by managed object ID (`group-v123`), full path as shown in `vmware_get_vm` (`Datacenter/folder/subfolder`) or a unique folder name. `recursive` includes all subfolders; `include_disks` adds virtual disks (label, capacity, file) and guest disk usage for each VM.

#### `vmware_get_vm`
Full detail of one VM by name or managed object ID (`vm-1234`): CPU, memory, disks with datastores, NICs with networks and MACs, guest OS, hostname, IP addresses, guest disk usage, VMware Tools status, host, cluster, folder, resource pool, uptime and snapshot summary.

#### `vmware_list_hosts`
ESXi hosts with cluster, connection/power state, maintenance mode, ESXi version, hardware model, CPU/memory capacity and usage, and VM count.

#### `vmware_list_clusters`
Clusters with datacenter, host counts, CPU/memory capacity and DRS/HA status.

#### `vmware_list_datastores`
Datastores with type, capacity, free space and used percent (sorted fullest first).

#### `vmware_list_networks`
Standard port groups, distributed port groups (with VLAN) and opaque networks.

#### `vmware_list_snapshots`
Snapshots of one VM or of all VMs; `older_than_days` finds forgotten snapshots.

#### `vmware_list_recent_tasks`
Recent tasks with state, progress, user, timestamps and errors.

#### `vmware_get_events`
Events for the whole inventory or for one entity (`vm`, `host`, `cluster`, `datacenter`, `datastore`) including its children, within the last `hours`.

#### `vmware_list_alarms`
All currently triggered alarms, red first.

### Write (require `VCENTER_WRITE_ENABLED=true`)

#### `vmware_vm_power`
`power_on`, `power_off`, `reset`, `suspend`, `shutdown_guest`, `reboot_guest`. Guest actions require VMware Tools. Already-reached states are a no-op.

#### `vmware_create_snapshot`
Create a snapshot, optionally with memory or a quiesced file system.

#### `vmware_revert_snapshot`
Revert a VM to a snapshot by name or id.

#### `vmware_delete_snapshot`
Delete a snapshot (optionally with its children); disks are consolidated.

#### `vmware_extend_disk`
Grow a virtual disk, either `add_gb` or to `new_size_gb`. The disk is chosen by its label from `vmware_get_vm` (e.g. `Hard disk 2`; optional when the VM has one disk). Disks can only grow. The VM must have no snapshots, and a thick-provisioned disk needs enough free space on its datastore; both are checked before the change. Only the virtual disk is resized, so the partition, LVM volume and file system in the guest must be extended afterwards (e.g. `growpart`, `lvextend`, `xfs_growfs`).

#### `vmware_host_maintenance_mode`
Enter or exit maintenance mode on an ESXi host.

VMs, hosts and other objects are resolved by exact name or managed object ID. If a name is not unique, the tool returns the matching IDs so you can choose one.

## Usage Examples

Once configured, you can use natural language commands with Claude:

- "Which vCenter am I connected to?"
- "List all powered-off VMs in cluster PROD-01"
- "Find the VM with IP 10.20.30.40"
- "Show details of VM redis-prod-01"
- "Which datastores are more than 80 % full?"
- "List all snapshots older than 7 days"
- "Which hosts are in maintenance mode?"
- "Show events for host esx01 in the last 12 hours"
- "Show triggered alarms"
- "Create a snapshot 'pre-patch' of redis-prod-01"
- "Gracefully shut down VM test-vm-05"
- "Delete snapshot 'pre-patch' on redis-prod-01"
- "Extend Hard disk 2 of redis-prod-01 by 50 GB"
- "Set the disk of log-server-01 to 6 TB"

## Requirements

- Python 3.10+
- Claude
- vCenter Server or ESXi 6.7+
- vSphere account; the password is stored in the OS keychain

Grant the account only the vSphere privileges it needs — a read-only role is enough unless you enable write mode. Extending a disk needs `Virtual machine > Configuration > Modify device settings` and `Datastore > Allocate space`.

## Installing uv (Recommended)

`uv` is an extremely fast Python package manager that simplifies running MCP servers. With `uv`, you don't need to manually create virtual environments or install dependencies - it handles everything automatically.

### macOS / Linux

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### macOS (Homebrew)

```bash
brew install uv
```

### Windows

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

> **Note:** Using `uv` is optional but recommended. If you prefer not to use it, you can use the standard `python` + `pip install` approach instead.

## Installation

1. Clone the repository:
```bash
git clone https://github.com/marekudlacek/mcp-vmware.git
cd mcp-vmware
```

2. Install dependencies (! only when uv is not used !):
```bash
pip install -r requirements.txt
```

## Configuration

Set the following environment variables:

| Variable | Required | Description |
|----------|----------|-------------|
| `VCENTER_HOST` | Yes | vCenter Server or ESXi host name (e.g., `vcenter.company.com`); a URL is accepted too |
| `VCENTER_LOGIN` | Yes | vSphere username (e.g., `user@vsphere.local` or `DOMAIN\user`) |
| `VCENTER_CREDENTIAL_SERVICE` | No | OS keychain service for the password. Default: `vcenter-mcp`. |
| `VCENTER_PORT` | No | HTTPS port. Default: `443`. |
| `VCENTER_VERIFY_SSL` | No | Verify the server certificate. Default: `true`. |
| `VCENTER_CA_BUNDLE` | No | Path to a CA certificate (PEM) used to verify the vCenter certificate, e.g. the vCenter root CA from `https://<vcenter>/certs/download.zip`. |
| `VCENTER_WRITE_ENABLED` | No | Allow power, snapshot and maintenance mode operations. Default: `false`. |

Store the password in the OS keychain before starting the server. The prompt hides the input:

```bash
VCENTER_LOGIN='user@vsphere.local' python mcp-vmware-vcenter.py --store-credentials password
```

The entry is indexed in the OS keychain by the service name (`vcenter-mcp`) and the login, so `VCENTER_LOGIN` must match the value in the MCP configuration. To change the password, run the command again. To use separate accounts for several vCenters, give each MCP server its own `VCENTER_CREDENTIAL_SERVICE` and set it when storing the password as well. With `uv`, use `uv run --with pyvmomi --with keyring --with fastmcp python mcp-vmware-vcenter.py --store-credentials password`.

## Setup for Claude Code

Add to your `~/.claude.json` or project's `.claude.json`:

```json
{
  "mcpServers": {
    "vmware": {
      "command": "python",
      "args": ["/path/to/mcp-vmware-vcenter.py"],
      "env": {
        "VCENTER_HOST": "vcenter.your-company.com",
        "VCENTER_LOGIN": "user@vsphere.local"
      }
    }
  }
}
```

Or with `uv` (recommended):

```json
{
  "mcpServers": {
    "vmware": {
      "command": "uv",
      "args": [
        "run",
        "--with", "pydantic",
        "--with", "fastmcp>=2.13.0",
        "--with", "pyvmomi",
        "--with", "keyring",
        "python",
        "/path/to/mcp-vmware-vcenter.py"
      ],
      "env": {
        "VCENTER_HOST": "vcenter.your-company.com",
        "VCENTER_LOGIN": "user@vsphere.local"
      }
    }
  }
}
```

## Quick Install via CLI

### With uv (recommended):

```bash
claude mcp add --transport stdio vmware \
  --env VCENTER_HOST=vcenter.your-company.com \
  --env VCENTER_LOGIN=user@vsphere.local \
  -- uv run --with pydantic --with "fastmcp>=2.13.0" --with pyvmomi --with keyring python /path/to/mcp-vmware-vcenter.py
```

### With python:

```bash
claude mcp add --transport stdio vmware \
  --env VCENTER_HOST=vcenter.your-company.com \
  --env VCENTER_LOGIN=user@vsphere.local \
  -- python /path/to/mcp-vmware-vcenter.py
```

Add `--env VCENTER_WRITE_ENABLED=true` to allow write operations.

## Setup for Claude Desktop

Add to your Claude Desktop configuration file:

**macOS:** `~/Library/Application Support/Claude/claude_desktop_config.json`
**Windows:** `%APPDATA%\Claude\claude_desktop_config.json`

```json
{
  "mcpServers": {
    "vmware": {
      "command": "uv",
      "args": [
        "run",
        "--with", "pydantic",
        "--with", "fastmcp>=2.13.0",
        "--with", "pyvmomi",
        "--with", "keyring",
        "python",
        "/path/to/mcp-vmware-vcenter.py"
      ],
      "env": {
        "VCENTER_HOST": "vcenter.your-company.com",
        "VCENTER_LOGIN": "user@vsphere.local"
      }
    }
  }
}
```

## Testing without a vCenter

The server can be tried against [vcsim](https://github.com/vmware/govmomi/tree/main/vcsim), the vCenter simulator:

```bash
docker run --rm -p 8989:8989 vmware/vcsim
# VCENTER_HOST=127.0.0.1 VCENTER_PORT=8989 VCENTER_LOGIN=user VCENTER_VERIFY_SSL=false
```

## License

MIT License
