from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

from .config import INVENTORY_PATH, OUTPUTS_ROOT
from .generator import GenerationError, resolve_run_root
from .inventory import (
    canonical_port_channel,
    infer_switch_platform,
    is_management_interface,
    load_inventory,
    path_uses_management_interface,
    resolve_mapping_path,
)
from .models import (
    HardwareEdge,
    HardwarePathSummary,
    HardwarePortAllocation,
    InventoryConnection,
    InventoryDevice,
    InventoryFile,
    RunMetadata,
    SwitchCommandPlan,
    SwitchConfigureRequest,
    SwitchConfigureResult,
    ValidationMessage,
)


class SwitchConfigError(GenerationError):
    pass


SSH_CONNECT_TIMEOUT_SECONDS = 10
# OS10 switches such as the 4148 can take ~40s to return one interface lookup.
SSH_COMMAND_TIMEOUT_SECONDS = 60


def configure_switches_for_run(
    run_id: str,
    request: SwitchConfigureRequest,
    *,
    inventory_path: Path = INVENTORY_PATH,
    outputs_root: Path = OUTPUTS_ROOT,
) -> SwitchConfigureResult:
    metadata = _load_run_metadata(run_id, outputs_root)
    inventory = load_inventory(inventory_path)
    hardware_by_id = {item.id: item for item in inventory.hardware}
    generated_switch_links = _load_generated_switch_links(run_id, metadata, outputs_root)
    plans = _build_plans(metadata, inventory, hardware_by_id, generated_switch_links)
    plans = _apply_command_overrides(plans, request)
    if not request.dry_run:
        for plan, device in plans:
            _execute_switch_plan(plan, device)
    return SwitchConfigureResult(
        run_id=run_id,
        applied=not request.dry_run,
        devices=[plan for plan, _device in plans],
        messages=[
            ValidationMessage(
                level="info",
                message="Applied switch configuration." if not request.dry_run else "Generated switch configuration preview.",
            )
        ],
    )


def _load_run_metadata(run_id: str, outputs_root: Path) -> RunMetadata:
    path = resolve_run_root(run_id, outputs_root) / "run_metadata.json"
    if not path.exists():
        raise SwitchConfigError(f"Run metadata not found for {run_id}")
    with path.open() as fh:
        return RunMetadata.model_validate(json.load(fh))


def _load_generated_switch_links(
    run_id: str,
    metadata: RunMetadata,
    outputs_root: Path,
) -> dict[tuple[str, str], str]:
    config_path = resolve_run_root(run_id, outputs_root) / metadata.topology_name / "config.json"
    if not config_path.exists():
        return {}

    with config_path.open() as fh:
        config = json.load(fh)

    links: dict[tuple[str, str], str] = {}
    for mapping in metadata.mappings:
        branch_name = mapping.generated_branch_name or mapping.branch_name
        edge_name = mapping.generated_edge_name or mapping.edge_name
        edge = _find_generated_edge(config, branch_name, edge_name)
        if edge is None:
            continue
        switches_by_name = {
            switch.get("name"): switch for switch in edge.get("l2_switches", []) if isinstance(switch, dict)
        }
        for original_name, generated_name in mapping.generated_l2_switch_names.items():
            switch = switches_by_name.get(generated_name)
            if not isinstance(switch, dict):
                continue
            _register_switch_links(links, original_name, switch)

    for branch in config.get("topology", {}).get("branches", []):
        for edge in branch.get("edges", []):
            for switch in edge.get("l2_switches", []):
                if not isinstance(switch, dict):
                    continue
                switch_name = switch.get("name")
                if not isinstance(switch_name, str) or not switch_name.strip():
                    continue
                _register_switch_links(links, switch_name, switch)
    return links


def _find_generated_edge(config: dict[str, object], branch_name: str, edge_name: str) -> dict[str, object] | None:
    topology = config.get("topology")
    if not isinstance(topology, dict):
        return None
    for branch in topology.get("branches", []):
        if not isinstance(branch, dict) or branch.get("name") != branch_name:
            continue
        for edge in branch.get("edges", []):
            if isinstance(edge, dict) and edge.get("name") == edge_name:
                return edge
        return None
    return None


def _register_switch_links(
    links: dict[tuple[str, str], str],
    switch_name: str,
    switch: dict[str, object],
) -> None:
    for interface in switch.get("interfaces", []):
        if not isinstance(interface, dict):
            continue
        interface_name = interface.get("name")
        link = interface.get("link")
        if not isinstance(interface_name, str) or not interface_name.strip():
            continue
        if not isinstance(link, str) or not link.strip():
            continue
        links[(switch_name, interface_name)] = link


def _build_plans(
    metadata: RunMetadata,
    inventory: InventoryFile,
    hardware_by_id: dict[str, HardwareEdge],
    generated_switch_links: dict[tuple[str, str], str],
) -> list[tuple[SwitchCommandPlan, InventoryDevice]]:
    device_states: dict[str, dict[str, object]] = {}
    for mapping in metadata.mappings:
        hardware = hardware_by_id.get(mapping.hardware_id)
        path = mapping.path or (hardware.path if hardware else None)
        if not hardware or not path or not path.complete:
            raise SwitchConfigError(f"Run {metadata.run_id} is missing complete path data for {mapping.hardware_id}")
        if path_uses_management_interface(path):
            raise SwitchConfigError(
                f"Run {metadata.run_id} uses a management interface in the path for {mapping.hardware_id}. "
                "Regenerate the run using data interfaces."
            )
        if not path.hops:
            raise SwitchConfigError(f"Run {metadata.run_id} has empty switch hops for {mapping.hardware_id}")

        hop_devices: list[InventoryDevice] = []
        for hop in path.hops:
            device = inventory.devices.get(hop.switch_id)
            if not device:
                raise SwitchConfigError(f"Run {metadata.run_id} is missing switch inventory data for {hop.switch_id}")
            _assert_supported_switch(device)
            hop_devices.append(device)

        for port in mapping.allocations:
            active_switch = _resolve_mapping_switch(port.switch_name, hop_devices, inventory)
            if port.switch_active_port and not active_switch:
                raise SwitchConfigError(
                    f"Run {metadata.run_id} contains an unsupported switch allocation for {port.switch_name}"
                )
            standby_switch_name = port.switch_standby_name or port.switch_name
            standby_switch = _resolve_mapping_switch(standby_switch_name, hop_devices, inventory)
            if port.switch_standby_port and not standby_switch:
                raise SwitchConfigError(
                    f"Run {metadata.run_id} contains an unsupported switch allocation for {standby_switch_name}"
                )
            if port.switch_active_port and active_switch:
                _assert_supported_switch(active_switch)
                port_state = _ensure_device_state(device_states, active_switch)
                _add_edge_port_to_state(
                    port_state,
                    hardware,
                    port,
                    standby=False,
                    generated_switch_links=generated_switch_links,
                )
                _add_access_vlan_state(
                    port_state,
                    port,
                    generated_switch_links,
                    interface_names=[port.switch_active_port],
                )
            if port.switch_standby_port and standby_switch:
                _assert_supported_switch(standby_switch)
                port_state = _ensure_device_state(device_states, standby_switch)
                _add_edge_port_to_state(
                    port_state,
                    hardware,
                    port,
                    standby=True,
                    generated_switch_links=generated_switch_links,
                )
                _add_access_vlan_state(
                    port_state,
                    port,
                    generated_switch_links,
                    interface_names=[port.switch_standby_port],
                )

        _apply_path_transport(
            path,
            hop_devices,
            mapping.allocations,
            device_states,
            inventory,
            generated_switch_links,
        )

        extra_switch_names = []
        hop_switch_ids = {device.id for device in hop_devices}
        for port in mapping.allocations:
            for switch_name in _allocation_switch_names(port):
                extra_switch = _resolve_mapping_switch(switch_name, hop_devices, inventory)
                if extra_switch is None or extra_switch.id in hop_switch_ids:
                    continue
                if switch_name not in extra_switch_names:
                    extra_switch_names.append(switch_name)

        for switch_name in extra_switch_names:
            extra_path = resolve_mapping_path(inventory, [switch_name], path.hypervisor_ip or "")
            if extra_path is None or not extra_path.complete or not extra_path.hops:
                continue
            extra_hops: list[InventoryDevice] = []
            for hop in extra_path.hops:
                device = inventory.devices.get(hop.switch_id)
                if not device:
                    extra_hops = []
                    break
                _assert_supported_switch(device)
                extra_hops.append(device)
            if not extra_hops:
                continue
            hop_switch_ids.update(device.id for device in extra_hops)
            _apply_path_transport(
                extra_path,
                extra_hops,
                mapping.allocations,
                device_states,
                inventory,
                generated_switch_links,
            )

    plans: list[tuple[SwitchCommandPlan, InventoryDevice]] = []
    for device_id in sorted(device_states):
        state = device_states[device_id]
        device = state["device"]
        commands = _render_commands(state)
        if not commands:
            continue
        plans.append(
            (
                SwitchCommandPlan(
                    device_id=device.id,
                    device_name=device.display_name,
                    device_ip=device.ip_address or "",
                    interface="multiple",
                    commands=commands,
                ),
                device,
            )
        )
    return plans


def _apply_path_transport(
    path: HardwarePathSummary,
    hop_devices: list[InventoryDevice],
    allocations: list[HardwarePortAllocation],
    device_states: dict[str, dict[str, object]],
    inventory: InventoryFile,
    generated_switch_links: dict[tuple[str, str], str],
) -> None:
    access_switch = hop_devices[0]
    upstream_switch = hop_devices[-1]
    access_ports = [
        port
        for port in allocations
        if _allocation_uses_switch(port, access_switch)
    ]
    upstream_ports = [
        port
        for port in allocations
        if _allocation_uses_switch(port, upstream_switch) and access_switch.id != upstream_switch.id
    ]
    access_transport_vlans = sorted(
        {
            vlan
            for port in access_ports
            for vlan in _transport_vlans_for_port(port, generated_switch_links)
        }
    )
    hypervisor_transport_vlans = sorted(
        {
            vlan
            for port in (access_ports + upstream_ports)
            for vlan in _transport_vlans_for_port(port, generated_switch_links)
        }
    )

    for i, (hop, hop_device) in enumerate(zip(path.hops, hop_devices)):
        hop_state = _ensure_device_state(device_states, hop_device)
        is_access = i == 0
        is_upstream = i == len(path.hops) - 1
        egress_port = _transport_interface(inventory.connections, hop.switch_id, hop.egress_port)
        ingress_port = _transport_interface(inventory.connections, hop.switch_id, hop.ingress_port)

        if hop.egress_port:
            if is_upstream:
                hypervisor_native = _connection_native_vlan(
                    inventory.connections,
                    hop.switch_id,
                    egress_port,
                    path.hypervisor_id,
                    None,
                )
                _add_shared_port(
                    hop_state,
                    egress_port,
                    description=_hypervisor_link_description(path),
                    native_vlan=hypervisor_native,
                )
                _add_shared_transport(hop_state, egress_port, hypervisor_transport_vlans)
                _add_shared_cleanup_vlans(hop_state, egress_port, hypervisor_transport_vlans)
                _add_upstream_vlan_state(hop_state, ingress_port, egress_port, access_transport_vlans)
                _add_hypervisor_vlan_state(hop_state, egress_port, hypervisor_transport_vlans)
            else:
                next_hop = path.hops[i + 1]
                next_device = hop_devices[i + 1]
                next_ingress = _transport_interface(inventory.connections, next_hop.switch_id, next_hop.ingress_port)
                # VLANs that start on the upstream switch do not cross this hop.
                vlans = access_transport_vlans
                _add_shared_port(
                    hop_state,
                    egress_port,
                    description=_switch_link_description(next_device, next_ingress),
                )
                _add_shared_transport(hop_state, egress_port, vlans)
                _add_shared_cleanup_vlans(hop_state, egress_port, vlans)
                _add_access_uplink_vlan_state(hop_state, egress_port, vlans)

        if hop.ingress_port and not is_access:
            prev_hop = path.hops[i - 1]
            prev_device = hop_devices[i - 1]
            prev_egress = _transport_interface(inventory.connections, prev_hop.switch_id, prev_hop.egress_port)
            vlans = access_transport_vlans
            uplink_native = _connection_native_vlan(
                inventory.connections,
                prev_hop.switch_id,
                prev_egress,
                hop.switch_id,
                ingress_port,
            )
            _add_shared_port(
                hop_state,
                ingress_port,
                description=_switch_link_description(prev_device, prev_egress),
                native_vlan=uplink_native,
            )
            _add_shared_transport(hop_state, ingress_port, vlans)
            _add_shared_cleanup_vlans(hop_state, ingress_port, vlans)
            _add_access_uplink_vlan_state(hop_state, ingress_port, vlans)


def _allocation_switch_names(port: HardwarePortAllocation) -> list[str]:
    names = []
    if port.switch_name:
        names.append(port.switch_name)
    if port.switch_standby_name and port.switch_standby_name not in names:
        names.append(port.switch_standby_name)
    return names


def _allocation_uses_switch(port: HardwarePortAllocation, switch: InventoryDevice) -> bool:
    names = _switch_name_candidates(switch)
    if port.switch_active_port and _normalize_switch_name(port.switch_name) in names:
        return True
    if port.switch_standby_port and _normalize_switch_name(port.switch_standby_name or port.switch_name) in names:
        return True
    return False


def _ensure_device_state(
    states: dict[str, dict[str, object]],
    device: InventoryDevice,
) -> dict[str, object]:
    if device.id not in states:
        states[device.id] = {
            "device": device,
            "family": _switch_family(device),
            "port_configs": {},
            "os9_vlans": defaultdict(lambda: {"member": set(), "untagged": set(), "tagged": set()}),
            "cleanup_ports": set(),
            "shared_cleanup_vlans": defaultdict(set),
        }
    return states[device.id]


def _port_link(
    port: HardwarePortAllocation,
    generated_switch_links: dict[tuple[str, str], str],
) -> str | None:
    if port.link:
        return port.link
    return generated_switch_links.get((port.switch_name, port.switch_active_port))


def _is_ha_interconnect_link(link: str | None) -> bool:
    if not link:
        return False
    # Reference HA cables are named like B1E1_HA. Inventory links for HA hardware
    # also contain "_ha_" inside the group id and must still be transported.
    return bool(re.search(r"(^|_)HA$", link.strip(), flags=re.IGNORECASE))


def _transport_vlans_for_port(
    port: HardwarePortAllocation,
    generated_switch_links: dict[tuple[str, str], str],
) -> list[int]:
    link = _port_link(port, generated_switch_links)
    if link is None:
        if not port.tagged_vlans:
            return []
    elif _is_ha_interconnect_link(link):
        return []
    return [vlan for vlan in port.switch_vlans if vlan is not None]


def _uses_vlan_stack_access(
    port: HardwarePortAllocation,
    generated_switch_links: dict[tuple[str, str], str],
) -> bool:
    if port.untagged_vlan is None or port.tagged_vlans:
        return False
    link = _port_link(port, generated_switch_links)
    if link is None:
        return True
    return _is_ha_interconnect_link(link)


def _add_edge_port_to_state(
    state: dict[str, object],
    hardware: HardwareEdge,
    port: HardwarePortAllocation,
    *,
    standby: bool,
    generated_switch_links: dict[tuple[str, str], str],
) -> None:
    interface_name = port.switch_standby_port if standby else port.switch_active_port
    if not interface_name:
        return
    config = _ensure_port_config(state, interface_name)
    config["description"] = _edge_port_description(hardware, port, standby=standby)
    config["native_vlan"] = port.untagged_vlan
    config["tagged_vlans"].update(port.tagged_vlans)
    config["shared"] = False
    config["flowcontrol_receive_on"] = True
    if _uses_vlan_stack_access(port, generated_switch_links):
        config["vlan_stack_access"] = True
    state["cleanup_ports"].add(interface_name)


def _add_access_vlan_state(
    state: dict[str, object],
    port: HardwarePortAllocation,
    generated_switch_links: dict[tuple[str, str], str],
    interface_names: list[str] | None = None,
) -> None:
    if state["family"] != "os9":
        return
    if interface_names is None:
        interface_names = [name for name in [port.switch_active_port, port.switch_standby_port] if name]
    else:
        interface_names = [name for name in interface_names if name]
    if not interface_names:
        return

    if port.tagged_vlans:
        if port.untagged_vlan is not None:
            vlan_state = state["os9_vlans"][port.untagged_vlan]
            vlan_state["untagged"].update(interface_names)
        for vlan in port.tagged_vlans:
            vlan_state = state["os9_vlans"][vlan]
            vlan_state["tagged"].update(interface_names)
        return

    if port.untagged_vlan is not None:
        vlan_state = state["os9_vlans"][port.untagged_vlan]
        target = "member" if _uses_vlan_stack_access(port, generated_switch_links) else "untagged"
        vlan_state[target].update(interface_names)


def _add_shared_port(
    state: dict[str, object],
    interface_name: str,
    *,
    description: str | None = None,
    native_vlan: int | None = None,
) -> None:
    if not interface_name:
        return
    config = _ensure_port_config(state, interface_name)
    if description:
        config["description"] = description
    if native_vlan is not None and config["native_vlan"] is None:
        config["native_vlan"] = native_vlan
    config["shared"] = True
    config["flowcontrol_receive_on"] = True


def _add_shared_transport(state: dict[str, object], interface_name: str, vlans: list[int]) -> None:
    if not interface_name or not vlans:
        return
    config = _ensure_port_config(state, interface_name)
    config["tagged_vlans"].update(vlans)
    if config["native_vlan"] in config["tagged_vlans"]:
        config["tagged_vlans"].discard(config["native_vlan"])


def _add_shared_cleanup_vlans(state: dict[str, object], interface_name: str, vlans: list[int]) -> None:
    if not interface_name or not vlans:
        return
    cleanup_targets = state["shared_cleanup_vlans"][interface_name]
    cleanup_targets.update(vlans)


def _add_access_uplink_vlan_state(
    state: dict[str, object],
    interface_name: str,
    transported_vlans: list[int],
) -> None:
    """Record OS9 tagged membership for a transit port. OS10 reads port_configs instead."""
    if state["family"] != "os9":
        return
    for vlan in transported_vlans:
        state["os9_vlans"][vlan]["tagged"].add(interface_name)


def _add_upstream_vlan_state(
    state: dict[str, object],
    access_port: str | None,
    hypervisor_port: str | None,
    transported_vlans: list[int],
) -> None:
    if state["family"] != "os9":
        return
    if not access_port or not hypervisor_port:
        return
    for vlan in transported_vlans:
        vlan_state = state["os9_vlans"][vlan]
        vlan_state["tagged"].add(access_port)
        vlan_state["tagged"].add(hypervisor_port)


def _add_hypervisor_vlan_state(
    state: dict[str, object],
    hypervisor_port: str,
    transported_vlans: list[int],
) -> None:
    if state["family"] != "os9":
        return
    if not hypervisor_port:
        return
    for vlan in transported_vlans:
        state["os9_vlans"][vlan]["tagged"].add(hypervisor_port)


def _ensure_port_config(state: dict[str, object], interface_name: str) -> dict[str, object]:
    if is_management_interface(interface_name):
        raise SwitchConfigError(f"Management interface {interface_name} cannot be configured for topology traffic.")
    port_configs = state["port_configs"]
    if interface_name not in port_configs:
        port_configs[interface_name] = {
            "description": None,
            "native_vlan": None,
            "tagged_vlans": set(),
            "vlan_stack_access": False,
            "shared": False,
            "flowcontrol_receive_on": False,
        }
    return port_configs[interface_name]


def _render_commands(state: dict[str, object]) -> list[str]:
    family = state["family"]
    if family == "os9":
        return _render_os9_commands(state)
    if family == "os10":
        return _render_os10_commands(state)
    if family == "eos":
        return _render_eos_commands(state)
    raise SwitchConfigError(f"Unsupported switch OS family: {family}")


def _render_os9_commands(state: dict[str, object]) -> list[str]:
    device = state["device"]
    running_config = _fetch_running_config(device)
    cleanup_memberships = _find_os9_cleanup_memberships(
        running_config,
        state["cleanup_ports"],
        state["shared_cleanup_vlans"],
    )
    commands = _render_os9_cleanup_commands(cleanup_memberships)

    for interface_name in sorted(state["port_configs"], key=_interface_sort_key):
        config = state["port_configs"][interface_name]
        commands.extend(
            [
                f"interface {_format_os9_interface(interface_name)}",
                f' description "{config["description"]}"' if config["description"] else None,
                " no ip address",
                " portmode hybrid",
                " switchport",
                " vlan-stack access" if config["vlan_stack_access"] else None,
                " no shutdown",
                " exit",
            ]
        )

    for vlan in sorted(state["os9_vlans"]):
        vlan_state = state["os9_vlans"][vlan]
        commands.extend(_render_os9_vlan_block(vlan, vlan_state))

    return [command for command in commands if command]


def _render_os9_vlan_block(vlan: int, vlan_state: dict[str, set[str]]) -> list[str]:
    commands = [
        f"interface Vlan {vlan}",
        " no ip address",
    ]
    if vlan_state["member"]:
        commands.append(" vlan-stack compatible")
        commands.extend(_os9_member_commands("member", vlan_state["member"]))
    if vlan_state["untagged"]:
        commands.extend(_os9_member_commands("untagged", vlan_state["untagged"]))
    if vlan_state["tagged"]:
        commands.extend(_os9_member_commands("tagged", vlan_state["tagged"]))
    if vlan_state["untagged"] or vlan_state["tagged"]:
        commands.append(" no ipv6 mld snooping")
    commands.extend([" no shutdown", " exit"])
    return commands


def _os10_port_layout(
    config: dict[str, object],
    native_vlan: int | None,
    tagged_vlans: set[int],
) -> str:
    """Return OS10 port layout: access, edge_trunk, or transit_trunk."""
    if native_vlan is not None and not config["shared"] and not tagged_vlans:
        return "access"
    if config["shared"] or (tagged_vlans and native_vlan is None):
        return "transit_trunk"
    if tagged_vlans and native_vlan is not None and not config["shared"]:
        return "edge_trunk"
    if native_vlan is not None:
        return "access"
    return "transit_trunk"


def _render_os10_commands(state: dict[str, object]) -> list[str]:
    device = state["device"]
    prepared: list[tuple[str, dict[str, object], int | None, set[int], str]] = []
    vlans: set[int] = set()
    for interface_name in sorted(state["port_configs"], key=_interface_sort_key):
        config = state["port_configs"][interface_name]
        existing = _fetch_os10_interface_config(device, interface_name) if config["shared"] else None
        native_vlan = config["native_vlan"]
        tagged_vlans = set(config["tagged_vlans"])
        if config["shared"]:
            _existing_native, existing_tagged = _parse_os10_interface_config(existing)
            tagged_vlans = _merge_shared_os10_tagged_vlans(
                existing_tagged,
                tagged_vlans,
                state["shared_cleanup_vlans"].get(interface_name, set()),
            )
        layout = _os10_port_layout(config, native_vlan, tagged_vlans)
        if layout == "edge_trunk" and native_vlan in tagged_vlans:
            tagged_vlans.discard(native_vlan)
        if native_vlan not in (None, 1):
            vlans.add(native_vlan)
        vlans.update(tagged_vlans)
        prepared.append((interface_name, config, native_vlan, tagged_vlans, layout))

    commands: list[str] = []
    for vlan in sorted(vlans):
        commands.extend([f"interface vlan {vlan}", " exit"])

    for interface_name, config, native_vlan, tagged_vlans, layout in prepared:
        commands.append(f"interface {_format_os10_interface(interface_name)}")
        if config["description"]:
            commands.append(f' description "{config["description"]}"')
        commands.append(" no shutdown")
        if layout == "access":
            commands.append(" switchport mode access")
            commands.append(f" switchport access vlan {native_vlan}")
        else:
            commands.append(" switchport mode trunk")
            if layout == "transit_trunk":
                # Lab uplinks/hypervisor trunks: tagged VLANs only.
                commands.append(" no switchport access vlan")
            else:
                commands.append(f" switchport access vlan {native_vlan}")
            if tagged_vlans:
                commands.append(" no switchport trunk allowed vlan")
                commands.append(f" switchport trunk allowed vlan {_collapse_vlan_ranges(sorted(tagged_vlans))}")
        if config["flowcontrol_receive_on"]:
            commands.append(" flowcontrol receive on")
        commands.append(" exit")
    return commands


def _render_eos_commands(state: dict[str, object]) -> list[str]:
    device = state["device"]
    prepared: list[tuple[str, dict[str, object], int | None, set[int]]] = []
    vlans: set[int] = set()
    for interface_name in sorted(state["port_configs"], key=_interface_sort_key):
        config = state["port_configs"][interface_name]
        existing = _fetch_eos_interface_config(device, interface_name) if config["shared"] else None
        native_vlan = config["native_vlan"]
        tagged_vlans = set(config["tagged_vlans"])
        if config["shared"]:
            existing_native, existing_tagged = _parse_eos_interface_config(existing)
            native_vlan = existing_native if existing_native is not None else native_vlan
            if native_vlan is None:
                native_vlan = 1
            tagged_vlans = _merge_shared_os10_tagged_vlans(
                existing_tagged,
                tagged_vlans,
                state["shared_cleanup_vlans"].get(interface_name, set()),
            )
        if native_vlan in tagged_vlans:
            tagged_vlans.discard(native_vlan)
        if native_vlan not in (None, 1):
            vlans.add(native_vlan)
        vlans.update(tagged_vlans)
        prepared.append((interface_name, config, native_vlan, tagged_vlans))

    commands: list[str] = []
    for vlan in sorted(vlans):
        commands.extend([f"vlan {vlan}", " exit"])
    for interface_name, config, native_vlan, tagged_vlans in prepared:
        commands.append(f"interface {_format_eos_interface(interface_name)}")
        if config["description"]:
            commands.append(f' description "{config["description"]}"')
        commands.append(" no shutdown")
        if config["shared"] or tagged_vlans:
            commands.append(" switchport mode trunk")
            commands.append(f" switchport trunk native vlan {native_vlan or 1}")
            if tagged_vlans:
                commands.append(f" switchport trunk allowed vlan {_collapse_vlan_ranges(sorted(tagged_vlans))}")
        elif config["vlan_stack_access"] and native_vlan is not None:
            commands.append(" switchport mode dot1q-tunnel")
            commands.append(f" switchport access vlan {native_vlan}")
        elif native_vlan is not None:
            commands.append(" switchport mode access")
            commands.append(f" switchport access vlan {native_vlan}")
        else:
            commands.append(" switchport mode trunk")
            commands.append(" switchport trunk native vlan 1")
        if config["flowcontrol_receive_on"]:
            commands.append(" flowcontrol receive on")
        commands.append(" exit")
    return commands


def _apply_command_overrides(
    plans: list[tuple[SwitchCommandPlan, InventoryDevice]],
    request: SwitchConfigureRequest,
) -> list[tuple[SwitchCommandPlan, InventoryDevice]]:
    if not request.command_overrides:
        return plans

    overrides_by_device: dict[str, list[str]] = {}
    for override in request.command_overrides:
        if override.device_id in overrides_by_device:
            raise SwitchConfigError(f"Duplicate command override supplied for {override.device_id}")
        overrides_by_device[override.device_id] = override.commands

    known_device_ids = {plan.device_id for plan, _device in plans}
    unknown_device_ids = sorted(device_id for device_id in overrides_by_device if device_id not in known_device_ids)
    if unknown_device_ids:
        raise SwitchConfigError(
            f"Command overrides include unknown switch device ids: {', '.join(unknown_device_ids)}"
        )

    updated_plans: list[tuple[SwitchCommandPlan, InventoryDevice]] = []
    for plan, device in plans:
        if plan.device_id in overrides_by_device:
            plan = plan.model_copy(update={"commands": overrides_by_device[plan.device_id]})
        updated_plans.append((plan, device))
    return updated_plans


def _assert_supported_switch(device: InventoryDevice) -> None:
    metadata_model = device.switch_metadata.model if device.switch_metadata else ""
    model = str(device.model or metadata_model)
    try:
        family = _switch_family(device)
    except SwitchConfigError as error:
        raise SwitchConfigError(f"Unsupported switch model for auto-config: {device.display_name} ({model})") from error
    if family not in {"os9", "os10", "eos"}:
        raise SwitchConfigError(f"Unsupported switch model for auto-config: {device.display_name} ({model})")
    metadata = device.switch_metadata
    if not metadata or not metadata.credentials.username or not metadata.credentials.password or not metadata.connections.ip:
        raise SwitchConfigError(f"Missing switch credentials for {device.display_name}")


def _switch_family(device: InventoryDevice) -> str:
    metadata = device.switch_metadata
    if metadata and getattr(metadata, "os_family", None):
        return str(metadata.os_family)
    model = str(device.model or (metadata.model if metadata else ""))
    _device_type, family = infer_switch_platform(model, device.display_name)
    if family:
        return family
    raise SwitchConfigError(f"Cannot infer switch OS family for {device.display_name} ({model})")


def _switch_link_description(device: InventoryDevice, remote_port: str | None) -> str:
    if not remote_port:
        return device.display_name
    return f"{device.display_name}:{_interface_terminal_label(remote_port)}"


def _hypervisor_link_description(path: HardwarePathSummary) -> str | None:
    if not path.hypervisor_name:
        return None
    if not path.hypervisor_id:
        return path.hypervisor_name
    return path.hypervisor_name


def _edge_port_description(hardware: HardwareEdge, port: HardwarePortAllocation, *, standby: bool) -> str:
    serial = hardware.standby_serial if standby else hardware.active_serial
    return f"Edge {hardware.model_suffix}_{serial}_{port.logical_interface}"


def _transport_interface(
    connections: list[InventoryConnection],
    device_id: str | None,
    interface_name: str | None,
) -> str | None:
    """Use the port-channel when this physical interface is a channel member."""
    if not device_id or not interface_name:
        return interface_name
    if canonical_port_channel(interface_name):
        return canonical_port_channel(interface_name)
    for connection in connections:
        for endpoint in (connection.a, connection.b):
            if endpoint.device_id == device_id and endpoint.interface == interface_name and endpoint.port_channel:
                return endpoint.port_channel
    return interface_name


def _endpoint_names(endpoint) -> set[str]:
    names = {endpoint.interface}
    if endpoint.port_channel:
        names.add(endpoint.port_channel)
    return names


def _connection_native_vlan(
    connections: list[InventoryConnection],
    left_device_id: str | None,
    left_interface: str | None,
    right_device_id: str | None,
    right_interface: str | None,
) -> int | None:
    for connection in connections:
        endpoints = {
            (connection.a.device_id, name)
            for name in _endpoint_names(connection.a)
        } | {
            (connection.b.device_id, name)
            for name in _endpoint_names(connection.b)
        }
        if left_device_id and left_interface and (left_device_id, left_interface) not in endpoints:
            continue
        if right_device_id and right_interface and (right_device_id, right_interface) not in endpoints:
            continue
        if right_device_id and right_interface is None and right_device_id not in {
            connection.a.device_id,
            connection.b.device_id,
        }:
            continue
        return connection.untagged_vlan
    return None


def _find_os9_cleanup_memberships(
    running_config: str,
    interfaces: set[str],
    shared_cleanup_vlans: dict[str, set[int]],
) -> dict[int, dict[str, set[str]]]:
    if not running_config or (not interfaces and not shared_cleanup_vlans):
        return {}
    formatted_interfaces = {_format_os9_interface(interface) for interface in interfaces}
    formatted_shared_vlan_interfaces: dict[int, set[str]] = defaultdict(set)
    for interface_name, vlans in shared_cleanup_vlans.items():
        formatted_name = _format_os9_interface(interface_name)
        for vlan in vlans:
            formatted_shared_vlan_interfaces[vlan].add(formatted_name)
    cleanup_memberships: dict[int, dict[str, set[str]]] = {}
    for vlan, section in _iter_os9_vlan_sections(running_config):
        cleanup_interfaces = set(formatted_interfaces)
        cleanup_interfaces.update(formatted_shared_vlan_interfaces.get(vlan, set()))
        if not cleanup_interfaces:
            continue
        existing_memberships = _extract_os9_memberships(section)
        vlan_cleanup = {
            command: members & cleanup_interfaces
            for command, members in existing_memberships.items()
        }
        # Moving a port to another untagged VLAN is the supported way to
        # remove it from VLAN 1 on OS9, so do not emit `no untagged` there.
        if vlan == 1:
            vlan_cleanup["untagged"] = set()
        if any(vlan_cleanup.values()):
            cleanup_memberships[vlan] = vlan_cleanup
    return cleanup_memberships


def _merge_shared_os10_tagged_vlans(
    existing_tagged: set[int],
    desired_tagged: set[int],
    cleanup_target_vlans: set[int],
) -> set[int]:
    merged = set(existing_tagged)
    merged.difference_update(cleanup_target_vlans)
    merged.update(desired_tagged)
    return merged


def _iter_os9_vlan_sections(running_config: str) -> list[tuple[int, str]]:
    sections: list[tuple[int, str]] = []
    matches = list(re.finditer(r"(?im)^interface vlan\s+(\d+)\s*$", running_config))
    for index, match in enumerate(matches):
        start = match.start()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(running_config)
        sections.append((int(match.group(1)), running_config[start:end]))
    return sections


def _extract_os9_memberships(section: str) -> dict[str, set[str]]:
    memberships = {"member": set(), "untagged": set(), "tagged": set()}
    for line in section.splitlines():
        match = re.match(r"\s*(member|untagged|tagged)\s+(.+)$", line, re.IGNORECASE)
        if not match:
            continue
        memberships[match.group(1).lower()].update(_expand_os9_interface_expression(match.group(2)))
    return memberships


def _render_os9_cleanup_commands(cleanup_memberships: dict[int, dict[str, set[str]]]) -> list[str]:
    commands: list[str] = []
    for vlan in sorted(cleanup_memberships):
        vlan_memberships = cleanup_memberships[vlan]
        if not any(vlan_memberships.values()):
            continue
        commands.append(f"interface Vlan {vlan}")
        if vlan_memberships["member"]:
            commands.extend(_os9_member_commands("no member", vlan_memberships["member"]))
        if vlan_memberships["untagged"]:
            commands.extend(_os9_member_commands("no untagged", vlan_memberships["untagged"]))
        if vlan_memberships["tagged"]:
            commands.extend(_os9_member_commands("no tagged", vlan_memberships["tagged"]))
        commands.append(" exit")
    return commands


def _expand_os9_interface_expression(expression: str) -> list[str]:
    parts = [part.strip() for part in expression.split(",") if part.strip()]
    expanded: list[str] = []
    current_prefix: str | None = None
    for part in parts:
        match = re.match(r"((?:[A-Za-z]+Ethernet)|(?:Port-channel))\s+(.+)$", part, re.IGNORECASE)
        if match:
            current_prefix = "Port-channel" if match.group(1).lower() == "port-channel" else match.group(1)
            expanded.append(f"{current_prefix} {match.group(2).strip()}")
            continue
        if current_prefix:
            expanded.append(f"{current_prefix} {part}")
    return expanded


def _os9_member_commands(command: str, interfaces: set[str]) -> list[str]:
    grouped: dict[str, list[str]] = defaultdict(list)
    for interface_name in sorted((_format_os9_interface(interface) for interface in interfaces), key=_interface_sort_key):
        if " " not in interface_name:
            raise SwitchConfigError(f"Cannot render OS9 interface expression for {interface_name}")
        prefix, suffix = interface_name.split(" ", 1)
        grouped[prefix].append(suffix)
    commands: list[str] = []
    for prefix in sorted(grouped):
        commands.append(f" {command} {prefix} {','.join(grouped[prefix])}")
    return commands


def _resolve_mapping_switch(
    switch_name: str,
    hop_devices: list[InventoryDevice],
    inventory: InventoryFile | None = None,
) -> InventoryDevice | None:
    normalized = _normalize_switch_name(switch_name)
    if not normalized:
        return None
    for candidate in hop_devices:
        if normalized in _switch_name_candidates(candidate):
            return candidate
    if inventory is None:
        return None
    for device in inventory.devices.values():
        if device.type == "switch" and normalized in _switch_name_candidates(device):
            return device
    return None


def _switch_name_candidates(device: InventoryDevice) -> set[str]:
    values = {device.id, device.display_name}
    if device.switch_metadata and device.switch_metadata.name:
        values.add(device.switch_metadata.name)
    return {_normalize_switch_name(value) for value in values if value}


def _normalize_switch_name(value: str | None) -> str:
    return (value or "").strip().lower()


def _parse_os10_interface_config(running_config: str) -> tuple[int | None, set[int]]:
    if not running_config:
        return None, set()
    native_vlan: int | None = None
    tagged_vlans: set[int] = set()
    for line in running_config.splitlines():
        access_match = re.match(r"\s*switchport access vlan\s+(\d+)\s*$", line, re.IGNORECASE)
        if access_match:
            native_vlan = int(access_match.group(1))
            continue
        trunk_match = re.match(r"\s*switchport trunk allowed vlan\s+(.+)$", line, re.IGNORECASE)
        if trunk_match:
            tagged_vlans.update(_expand_vlan_ranges(trunk_match.group(1).strip()))
    return native_vlan, tagged_vlans


def _collapse_vlan_ranges(vlans: list[int]) -> str:
    if not vlans:
        return ""
    ranges: list[str] = []
    start = previous = vlans[0]
    for vlan in vlans[1:]:
        if vlan == previous + 1:
            previous = vlan
            continue
        ranges.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = vlan
    ranges.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(ranges)


def _expand_vlan_ranges(value: str) -> set[int]:
    vlans: set[int] = set()
    for part in value.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            vlans.update(range(start, end + 1))
            continue
        vlans.add(int(token))
    return vlans


def _format_os9_interface(interface_name: str) -> str:
    normalized = interface_name.replace(" ", "").lower()
    port_channel = canonical_port_channel(normalized)
    if port_channel:
        return f"Port-channel {port_channel.removeprefix('port-channel')}"
    for raw_prefix, display_prefix in (
        ("fortygigabitethernet", "FortyGigabitEthernet "),
        ("tengigabitethernet", "TenGigabitEthernet "),
        ("managementethernet", "ManagementEthernet "),
        ("gigabitethernet", "GigabitEthernet "),
    ):
        if normalized.startswith(raw_prefix):
            return f"{display_prefix}{normalized[len(raw_prefix):]}"
    return interface_name


def _format_os10_interface(interface_name: str) -> str:
    normalized = interface_name.replace(" ", "").lower()
    port_channel = canonical_port_channel(normalized)
    if port_channel:
        return port_channel
    if normalized.startswith("ethernet"):
        return normalized
    if normalized.startswith("eth"):
        return f"ethernet{normalized[3:]}"
    return normalized


def _format_eos_interface(interface_name: str) -> str:
    normalized = interface_name.replace(" ", "").lower()
    port_channel = canonical_port_channel(normalized)
    if port_channel:
        return f"Port-Channel{port_channel.removeprefix('port-channel')}"
    if normalized.startswith("ethernet"):
        return f"Ethernet{normalized[len('ethernet'):]}"
    if normalized.startswith("eth"):
        return f"Ethernet{normalized[3:]}"
    return interface_name


def _fetch_eos_interface_config(device: InventoryDevice, interface_name: str) -> str:
    formatted = _format_eos_interface(interface_name)
    return _run_ssh_script(
        device,
        [
            "terminal length 0",
            f"show running-config interfaces {formatted}",
            "exit",
        ],
        f"interface config lookup failed for {device.display_name} {formatted}",
    )


def _parse_eos_interface_config(running_config: str | None) -> tuple[int | None, set[int]]:
    if not running_config:
        return None, set()
    native_vlan: int | None = None
    tagged_vlans: set[int] = set()
    for line in running_config.splitlines():
        native_match = re.match(r"\s*switchport trunk native vlan\s+(\d+)\s*$", line, re.IGNORECASE)
        if native_match:
            native_vlan = int(native_match.group(1))
            continue
        access_match = re.match(r"\s*switchport access vlan\s+(\d+)\s*$", line, re.IGNORECASE)
        if access_match and native_vlan is None:
            native_vlan = int(access_match.group(1))
            continue
        trunk_match = re.match(r"\s*switchport trunk allowed vlan\s+(.+)$", line, re.IGNORECASE)
        if not trunk_match:
            continue
        value = re.sub(r"^(?:add|remove|except)\s+", "", trunk_match.group(1).strip(), flags=re.IGNORECASE)
        if not value or value.lower() in {"all", "none"}:
            continue
        tagged_vlans.update(_expand_vlan_ranges(value))
    return native_vlan, tagged_vlans


def _interface_terminal_label(interface_name: str | None) -> str:
    if not interface_name:
        return ""
    cleaned = interface_name.replace(" ", "")
    if "/" not in cleaned:
        return cleaned
    return cleaned.split("/")[-1]


def _interface_sort_key(interface_name: str) -> tuple[str, list[int], str]:
    normalized = interface_name.replace(" ", "")
    prefix = re.sub(r"[\d/].*$", "", normalized).lower()
    numbers = [int(part) for part in re.findall(r"\d+", normalized)]
    return prefix, numbers, normalized.lower()


def _fetch_running_config(device: InventoryDevice) -> str:
    return _run_ssh_script(
        device,
        [
            "terminal length 0",
            "show running-config",
            "exit",
        ],
        f"running-config lookup failed for {device.display_name}",
    )


def _fetch_os10_interface_config(device: InventoryDevice, interface_name: str) -> str:
    return _run_ssh_script(
        device,
        [
            "terminal length 0",
            f"show running-configuration interface {_format_os10_interface(interface_name)}",
            "exit",
        ],
        f"interface config lookup failed for {device.display_name} {_format_os10_interface(interface_name)}",
    )


def _run_ssh_script(device: InventoryDevice, script_lines: list[str], error_prefix: str) -> str:
    command = _build_ssh_command(device, force_tty=False)
    try:
        result = subprocess.run(
            command,
            input="\n".join(script_lines) + "\n",
            text=True,
            check=True,
            capture_output=True,
            timeout=SSH_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise SwitchConfigError(
            f"{error_prefix}: timed out after {SSH_COMMAND_TIMEOUT_SECONDS}s while waiting for switch response"
        ) from error
    except subprocess.CalledProcessError as error:
        raise SwitchConfigError(f"{error_prefix}: {error.stderr.strip() or error.stdout.strip()}") from error
    return result.stdout


def _execute_switch_plan(plan: SwitchCommandPlan, device: InventoryDevice) -> None:
    command = _build_ssh_command(device, force_tty=False)
    payload = "configure terminal\n" + "\n".join(plan.commands) + "\nend\nwrite memory\n"
    try:
        subprocess.run(
            command,
            input=payload,
            text=True,
            check=True,
            capture_output=True,
            timeout=SSH_COMMAND_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise SwitchConfigError(
            f"Switch config failed for {device.display_name}: timed out after "
            f"{SSH_COMMAND_TIMEOUT_SECONDS}s while waiting for switch response"
        ) from error
    except subprocess.CalledProcessError as error:
        raise SwitchConfigError(
            f"Switch config failed for {device.display_name}: {error.stderr.strip() or error.stdout.strip()}"
        ) from error


def _build_ssh_command(device: InventoryDevice, *, force_tty: bool) -> list[str]:
    if not shutil.which("sshpass"):
        raise SwitchConfigError(
            "sshpass is required for switch auto-config. Install the host package `sshpass` and retry."
        )
    metadata = device.switch_metadata
    if not metadata:
        raise SwitchConfigError(f"Missing switch metadata for {device.display_name}")

    command = [
        "sshpass",
        "-p",
        metadata.credentials.password,
        "ssh",
        "-F",
        "/dev/null",
        "-o",
        "BatchMode=no",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        f"ConnectTimeout={SSH_CONNECT_TIMEOUT_SECONDS}",
        "-o",
        "ConnectionAttempts=1",
        "-o",
        "PreferredAuthentications=password",
        "-o",
        "PubkeyAuthentication=no",
        "-o",
        "KbdInteractiveAuthentication=no",
        "-o",
        "NumberOfPasswordPrompts=1",
        "-o",
        "KexAlgorithms=+diffie-hellman-group14-sha1,diffie-hellman-group-exchange-sha1,diffie-hellman-group1-sha1",
        "-o",
        "HostKeyAlgorithms=+ssh-rsa",
    ]
    if force_tty:
        # Leave PTY allocation optional. These switches accept piped CLI commands
        # without a PTY, and forcing one can leave non-interactive sessions stuck
        # at the prompt after command output.
        command.append("-tt")
    if metadata.connections.port:
        command.extend(["-p", str(metadata.connections.port)])
    command.append(f"{metadata.credentials.username}@{metadata.connections.ip}")
    return command
