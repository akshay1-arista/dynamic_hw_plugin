import json

import pytest

from app.inventory import build_inventory, resolve_mapping_path
from app.models import SwitchConfigureRequest
from app.run_history import load_saved_run
from app.switch_config import SwitchConfigError, configure_switches_for_run


@pytest.fixture
def graph():
    devices = {
        name: {
            "id": name,
            "type": "switch",
            "display_name": name,
            "model": "Dell-3048",
            "ip_address": f"10.0.0.{index}",
            "switch_metadata": {
                "name": name, "model": "Dell-3048", "os_family": "os9",
                "connections": {"ip": f"10.0.0.{index}"},
                "credentials": {"username": "test", "password": "test"},
            },
        }
        for index, name in enumerate(("access", "transit", "upstream"), start=1)
    }
    devices.update({
        "edge": {
            "id": "edge", "type": "edge", "display_name": "edge",
            "model": "edge710", "serial_number": "SERIAL1", "hypervisor_ip": "10.0.0.20",
        },
        "hypervisor": {
            "id": "hypervisor", "type": "hypervisor", "display_name": "hypervisor",
            "ip_address": "10.0.0.20",
        },
    })
    connections = [
        _connection("edge-access", "edge", "GE1", "access", "gigabitethernet1/1", "edge-access"),
        _connection("access-transit", "access", "tengigabitethernet1/49", "transit", "tengigabitethernet1/49"),
        _connection("transit-upstream", "transit", "tengigabitethernet1/50", "upstream", "tengigabitethernet1/50"),
        _connection("hypervisor-access", "upstream", "tengigabitethernet1/51", "hypervisor", "vmnic0", "hypervisor-access"),
    ]
    return {"devices": devices, "connections": connections}


def _connection(identifier, left, left_port, right, right_port, role="switch-uplink"):
    return {
        "id": identifier,
        "a": {"device_id": left, "interface": left_port},
        "b": {"device_id": right, "interface": right_port},
        "role": role,
    }


def _resolve(inventory):
    return resolve_mapping_path(inventory, ["access"], "10.0.0.20", "vmnic0")


@pytest.mark.parametrize("management_port", [
    "managementethernet1/1", "ManagementEthernet 1/1", "Ma1/1",
    "mgmt1/1/1", "Mgmt 0", "Management1", "ma1", "me1", "mgmt",
])
@pytest.mark.parametrize("endpoint", ["a", "b"])
def test_management_shortcut_is_ignored_in_both_directions(graph, management_port, endpoint):
    shortcut = _connection("management-shortcut", "access", "gigabitethernet1/44", "upstream", "gigabitethernet1/44")
    shortcut[endpoint]["interface"] = management_port
    # Management ports remain invalid even with a misleading port-channel annotation.
    shortcut[endpoint]["port_channel"] = "port-channel1"
    graph["connections"].insert(0, shortcut)
    inventory = build_inventory(graph["devices"], graph["connections"])

    path = _resolve(inventory)

    assert path is not None and path.complete
    assert [hop.switch_id for hop in path.hops] == ["access", "transit", "upstream"]
    assert [hop.switch_id for hop in inventory.hardware[0].path.hops] == ["access", "transit", "upstream"]
    # Inventory still describes the physical management cable.
    assert shortcut["id"] in {connection.id for connection in inventory.connections}


@pytest.mark.parametrize("role", [None, "switch-uplink"])
@pytest.mark.parametrize("reverse", [False, True])
def test_management_only_uplink_does_not_resolve(graph, role, reverse):
    shortcut = _connection("management-shortcut", "access", "managementethernet1/1", "upstream", "gigabitethernet1/44", role)
    if reverse:
        shortcut["a"], shortcut["b"] = shortcut["b"], shortcut["a"]
    graph["connections"] = [graph["connections"][0], shortcut, graph["connections"][-1]]
    inventory = build_inventory(graph["devices"], graph["connections"])

    assert _resolve(inventory) is None
    assert inventory.hardware[0].path_complete is False
    assert inventory.hardware[0].auto_config_ready is False


@pytest.mark.parametrize("endpoint,management_port", [("a", "mgmt1/1/1"), ("b", "Management0")])
@pytest.mark.parametrize("role", [None, "hypervisor-access"])
def test_hypervisor_management_link_is_not_a_terminal(graph, endpoint, management_port, role):
    link = graph["connections"][-1]
    link[endpoint]["interface"] = management_port
    link["role"] = role
    inventory = build_inventory(graph["devices"], graph["connections"])

    # Also reject management links when no specific hypervisor NIC was requested.
    assert resolve_mapping_path(inventory, ["access"], "10.0.0.20") is None
    assert inventory.hardware[0].path_complete is False


def test_edge_management_link_is_not_allocated_for_traffic(graph):
    graph["connections"][0]["b"]["interface"] = "Management1"
    inventory = build_inventory(graph["devices"], graph["connections"])

    assert inventory.hardware[0].ports == []
    assert inventory.hardware[0].path_complete is False


def _save_run(tmp_path, graph, *, path_port=None, allocation_port="gigabitethernet1/1", legacy=False, status_only=False):
    inventory = build_inventory(graph["devices"], graph["connections"])
    path = _resolve(inventory).model_dump(mode="json")
    if path_port:
        hop_index, field, interface = path_port
        path["hops"][hop_index][field] = interface
    if legacy:
        path = {
            "access_switch_id": "access", "access_switch_name": "access",
            "access_uplink_port": "ManagementEthernet 1/1",
            "upstream_switch_id": "upstream", "upstream_switch_name": "upstream",
            "upstream_access_port": "gigabitethernet1/44", "upstream_hypervisor_port": "tengigabitethernet1/51",
            "hypervisor_id": "hypervisor", "hypervisor_ip": "10.0.0.20", "complete": True,
        }
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(json.dumps(graph))
    outputs_root = tmp_path / "outputs"
    run_root = outputs_root / "run123-saved"
    run_root.mkdir(parents=True)
    metadata = {
        "run_id": "run123", "topology_name": "saved-topology", "reference_topology_id": "3-site",
        "can_configure_switches": True,
        "request": {"topology_name": "saved-topology", "reference_topology_id": "3-site"},
        "mappings": [{
            "hardware_id": "edge", "branch_name": "branch2", "edge_name": "b2-edge1",
            "path": None if status_only else path,
            "allocations": [{
                "reference_interface": "GE1", "logical_interface": "GE1", "link": "lan1",
                "switch_name": "access", "switch_active_port": allocation_port,
                "switch_vlans": [101], "untagged_vlan": 101,
            }],
        }],
        "mapping_statuses": [{
            "hardware_id": "edge", "hardware_display_name": "edge",
            "branch_name": "branch2", "edge_name": "b2-edge1",
            "path_resolved": True, "auto_config_ready": True, "path": path,
        }],
    }
    metadata_path = run_root / "run_metadata.json"
    metadata_path.write_text(json.dumps(metadata))
    return inventory_path, outputs_root, metadata_path


@pytest.mark.parametrize("status_only", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_saved_management_path_is_marked_unusable(tmp_path, graph, legacy, status_only):
    inventory_path, outputs_root, metadata_path = _save_run(
        tmp_path, graph, path_port=(1, "ingress_port", "mgmt1/1/1"), legacy=legacy, status_only=status_only,
    )
    original = metadata_path.read_text()

    result = load_saved_run("run123", inventory_path=inventory_path, outputs_root=outputs_root).result

    assert result.can_configure_switches is False
    status = result.mapping_statuses[0]
    assert status.path_resolved is False
    assert status.auto_config_ready is False
    assert status.path.complete is False
    assert "management interface" in status.reason
    assert metadata_path.read_text() == original


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("path_port", [
    (0, "egress_port", "managementethernet1/1"),
    (1, "ingress_port", "mgmt1/1/1"),
    (2, "egress_port", "Ma1"),
])
def test_saved_management_path_is_rejected_before_ssh(tmp_path, graph, monkeypatch, dry_run, path_port):
    inventory_path, outputs_root, _ = _save_run(tmp_path, graph, path_port=path_port)

    def unexpected_ssh(*args, **kwargs):
        pytest.fail("A management path must be rejected before any SSH session")

    monkeypatch.setattr("app.switch_config._run_ssh_script", unexpected_ssh)
    with pytest.raises(SwitchConfigError, match="management interface"):
        configure_switches_for_run(
            "run123", SwitchConfigureRequest(dry_run=dry_run),
            inventory_path=inventory_path, outputs_root=outputs_root,
        )


def test_management_allocation_is_rejected_even_on_a_data_path(tmp_path, graph, monkeypatch):
    inventory_path, outputs_root, _ = _save_run(tmp_path, graph, allocation_port="Management1")

    def unexpected_ssh(*args, **kwargs):
        pytest.fail("A management allocation must be rejected before any SSH session")

    monkeypatch.setattr("app.switch_config._run_ssh_script", unexpected_ssh)
    with pytest.raises(SwitchConfigError, match="Management interface"):
        configure_switches_for_run(
            "run123", SwitchConfigureRequest(dry_run=False),
            inventory_path=inventory_path, outputs_root=outputs_root,
        )


def test_saved_data_path_remains_ready(tmp_path, graph):
    inventory_path, outputs_root, _ = _save_run(tmp_path, graph)

    result = load_saved_run("run123", inventory_path=inventory_path, outputs_root=outputs_root).result

    assert result.can_configure_switches is True
    assert result.mapping_statuses[0].path_resolved is True
    assert result.mapping_statuses[0].auto_config_ready is True
    assert result.mapping_statuses[0].reason is None
