import json
import ssl

import httpx
import pytest

from app.discovery import (
    DiscoveryError,
    LabNavigatorClient,
    _build_wiremap_connection,
    _inventory_switch_device,
    _resolve_wiremap_remote_device,
    apply_inventory_import,
    apply_inventory_refresh,
    preview_inventory_import,
    preview_inventory_refresh,
)
from app.models import HardwareImportRequest, InventoryDevice, InventoryRefreshRequest


class StubLabNavigatorClient:
    def close(self):
        return None

    def search(self, query):
        if query == "10.0.0.10":
            return [{"id": 11, "name": "access-sw", "ip_address": "10.0.0.10", "device_model": "Dell-3048", "device_type": "switch"}]
        if query == "access-sw":
            return [{"id": 11, "name": "access-sw", "ip_address": "10.0.0.10", "device_model": "Dell-3048", "device_type": "switch"}]
        if query == "10.0.0.20":
            return [{"id": 33, "name": "esxi-01", "ip_address": "10.0.0.20", "device_model": "ESXi", "device_type": "server"}]
        if query == "agg-sw":
            return [{"id": 22, "name": "agg-sw", "ip_address": "10.0.0.11", "device_model": "Dell-4048", "device_type": "switch"}]
        if query == "esxi-01":
            return [{"id": 33, "name": "esxi-01", "ip_address": "10.0.0.20", "device_model": "ESXi", "device_type": "server"}]
        return []

    def get_wiremap(self, device_id):
        if device_id == 101:
            return {
                "connections": [
                    {
                        "interface_name": "GE1",
                        "remote_device": {
                            "id": 11,
                            "name": "access-sw",
                            "ip_address": "10.0.0.10",
                            "device_type": "switch",
                            "device_model": "Dell-3048",
                        },
                        "remote_interface_name": "Gi1/10",
                        "remote_vlans": "Untagged: 300|Tagged: 301",
                    }
                ]
            }
        if device_id == 11:
            return {
                "connections": [
                    {
                        "interface_name": "Te1/1",
                        "remote_device": "agg-sw",
                        "remote_interface": "Te1/49",
                    }
                ]
            }
        if device_id == 22:
            return {
                "connections": [
                    {
                        "interface_name": "Te1/49",
                        "remote_device": "access-sw",
                        "remote_interface": "Te1/1",
                    },
                    {
                        "interface_name": "Te1/50",
                        "remote_device": "esxi-01",
                        "remote_interface": "vmnic0",
                    },
                ]
            }
        return {"connections": []}


class ImportLabNavigatorClient:
    devices = {
        101: {
            "id": 101,
            "name": "edge-active",
            "hostname": "edge-active",
            "ip_address": "10.0.0.101",
            "serial_number": "ACTIVE1",
            "device_type": "edge",
            "device_model": "edge6X0",
        },
        102: {
            "id": 102,
            "name": "edge-standby",
            "hostname": "edge-standby",
            "ip_address": "10.0.0.102",
            "serial_number": "STANDBY1",
            "device_type": "edge",
            "device_model": "edge6X0",
        },
        11: {
            "id": 11,
            "name": "access-sw",
            "ip_address": "10.0.0.10",
            "device_type": "switch",
            "device_model": "Dell-3048",
        },
        33: {
            "id": 33,
            "name": "esxi-01",
            "ip_address": "10.0.0.20",
            "device_type": "server",
            "device_model": "ESXi",
        },
    }

    def close(self):
        return None

    def search(self, query):
        if query == "ambiguous":
            return [self.devices[101], self.devices[102]]
        return [device for device in self.devices.values() if query in {device["name"], device.get("ip_address"), device.get("serial_number")}]

    def get_inventory_device(self, device_id):
        return self.devices[device_id]

    def get_wiremap(self, device_id):
        if device_id == 101:
            return {
                "connections": [
                    {
                        "interface_name": "GE1",
                        "remote_device": self.devices[11],
                        "remote_interface_name": "Gi1/10",
                    }
                ]
            }
        if device_id == 102:
            return {
                "connections": [
                    {
                        "interface_name": "GE1",
                        "remote_device": self.devices[11],
                        "remote_interface_name": "Gi1/20",
                    }
                ]
            }
        if device_id == 11:
            return {
                "connections": [
                    {
                        "interface_name": "Gi1/48",
                        "remote_device": self.devices[33],
                        "remote_interface_name": "vmnic0",
                    }
                ]
            }
        if device_id == 33:
            return {
                "connections": [
                    {
                        "interface_name": "vmnic0",
                        "remote_device": self.devices[11],
                        "remote_interface_name": "Gi1/48",
                    }
                ]
            }
        return {"connections": []}


def empty_inventory_path(tmp_path):
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(json.dumps({"devices": {}, "connections": [], "allocations": []}))
    return inventory_path


def test_inventory_import_apply_adds_ha_pair_with_wiremap(tmp_path):
    result = apply_inventory_import(
        HardwareImportRequest.model_validate(
            {
                "targets": [
                    {"lab_navigator_id": 101, "role": "active"},
                    {"lab_navigator_id": 102, "role": "standby"},
                ]
            }
        ),
        inventory_path=empty_inventory_path(tmp_path),
        client=ImportLabNavigatorClient(),
    )

    hardware = result.inventory.hardware[0]
    ports = {port.logical_interface: port for port in hardware.ports}

    assert hardware.ha is True
    assert hardware.active_serial == "ACTIVE1"
    assert hardware.standby_serial == "STANDBY1"
    assert ports["GE1"].switch_active_port == "gigabitethernet1/10"
    assert ports["GE1"].switch_standby_port == "gigabitethernet1/20"
    assert any(device.type == "hypervisor" and device.display_name == "esxi-01" for device in result.inventory.devices.values())


class FlakyAccessSwitchClient(ImportLabNavigatorClient):
    def get_wiremap(self, device_id):
        if device_id == 11:
            raise DiscoveryError("Lab Navigator request failed with HTTP 502 for /api/device/11/wiremap")
        return super().get_wiremap(device_id)


def test_inventory_import_keeps_edge_when_access_switch_wiremap_fails(tmp_path):
    result = apply_inventory_import(
        HardwareImportRequest.model_validate({"targets": [{"lab_navigator_id": 101}]}),
        inventory_path=empty_inventory_path(tmp_path),
        client=FlakyAccessSwitchClient(),
    )

    assert "edge-active" in {device.display_name for device in result.inventory.devices.values()}
    assert "access-sw" in {device.display_name for device in result.inventory.devices.values()}
    assert any(connection.role == "edge-access" for connection in result.inventory.connections)
    assert result.summary.status == "partial"
    assert "skipped switch wiremaps: access-sw" in result.summary.targets[0].labels


class DownstreamFlakySwitchClient(ImportLabNavigatorClient):
    def __init__(self):
        self.devices = {
            **ImportLabNavigatorClient.devices,
            22: {
                "id": 22,
                "name": "agg-sw",
                "ip_address": "10.0.0.11",
                "device_type": "switch",
                "device_model": "Dell-4048",
            },
        }
        self.wiremap_ids: list[int] = []

    def get_wiremap(self, device_id):
        self.wiremap_ids.append(device_id)
        if device_id == 22:
            raise DiscoveryError("Lab Navigator request failed with HTTP 502 for /api/device/22/wiremap")
        if device_id == 11:
            return {
                "connections": [
                    {
                        "interface_name": "Gi1/48",
                        "remote_device": self.devices[33],
                        "remote_interface_name": "vmnic0",
                    },
                    {
                        "interface_name": "Gi1/52",
                        "remote_device": self.devices[22],
                        "remote_interface_name": "Te1/49",
                    },
                ]
            }
        return super().get_wiremap(device_id)


def test_inventory_import_skips_failed_downstream_switch_wiremap(tmp_path):
    client = DownstreamFlakySwitchClient()
    result = apply_inventory_import(
        HardwareImportRequest.model_validate({"targets": [{"lab_navigator_id": 101}]}),
        inventory_path=empty_inventory_path(tmp_path),
        client=client,
    )

    assert 22 in client.wiremap_ids
    assert "edge-active" in {device.display_name for device in result.inventory.devices.values()}
    assert "access-sw" in {device.display_name for device in result.inventory.devices.values()}
    assert any(device.type == "hypervisor" and device.display_name == "esxi-01" for device in result.inventory.devices.values())
    assert result.summary.status == "partial"
    assert "skipped switch wiremaps: agg-sw" in result.summary.targets[0].labels


def test_inventory_import_apply_adds_server_and_switch_wiremap(tmp_path):
    result = apply_inventory_import(
        HardwareImportRequest.model_validate({"targets": [{"lab_navigator_id": 33}]}),
        inventory_path=empty_inventory_path(tmp_path),
        client=ImportLabNavigatorClient(),
    )

    assert result.inventory.devices["esxi_01"].type == "hypervisor"
    assert result.inventory.devices["access_sw"].type == "switch"
    assert any(connection.role == "hypervisor-access" for connection in result.inventory.connections)


def test_inventory_import_preview_rejects_ambiguous_query(tmp_path):
    with pytest.raises(DiscoveryError, match="matched multiple devices"):
        preview_inventory_import(
            HardwareImportRequest.model_validate({"targets": [{"query": "ambiguous"}]}),
            inventory_path=empty_inventory_path(tmp_path),
            client=ImportLabNavigatorClient(),
        )


def test_inventory_import_and_refresh_use_family_and_exact_sku(tmp_path):
    class ModelClient(ImportLabNavigatorClient):
        def get_wiremap(self, device_id):
            return {**super().get_wiremap(device_id), "device": self.devices[device_id]}

    client = ModelClient()
    client.devices = {
        **client.devices,
        101: {
            **client.devices[101],
            "device_model": "VeloCloud-edge7x0",
            "display_model": "VeloCloud-722",
        },
    }
    inventory_path = empty_inventory_path(tmp_path)

    imported = apply_inventory_import(
        HardwareImportRequest.model_validate({"targets": [{"lab_navigator_id": 101}]}),
        inventory_path=inventory_path,
        client=client,
    )
    hardware = imported.inventory.hardware[0]
    assert (hardware.model, hardware.model_suffix) == ("edge7X0", "722")

    client.devices[101]["display_model"] = "VeloCloud-742"
    refreshed = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=[hardware.id]),
        inventory_path=inventory_path,
        client=client,
    )
    hardware = refreshed.inventory.hardware[0]
    assert (hardware.model, hardware.model_suffix) == ("edge7X0", "742")
    saved_edge = json.loads(inventory_path.read_text())["devices"][hardware.id]
    assert (saved_edge["model"], saved_edge["model_suffix"]) == ("edge7X0", "742")


def test_inventory_refresh_preview_adds_upstream_path(tmp_path):
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                        "hypervisor_ip": "10.0.0.20",
                        "vlan_range": {"start": 200, "end": 210},
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-3048",
                        "ip_address": "10.0.0.10",
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-3048",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                },
                "connections": [
                    {
                        "id": "edge-1-ge1-access",
                        "a": {"device_id": "edge-1-active", "interface": "GE1"},
                        "b": {"device_id": "access_sw", "interface": "Gi1/1"},
                        "role": "edge-access",
                    }
                ],
            }
        )
    )

    result = preview_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=StubLabNavigatorClient(),
    )

    summaries = [item.summary for item in result.changes]
    assert any("Add switch agg-sw" in summary for summary in summaries)
    assert any("Add hypervisor esxi-01" in summary for summary in summaries)
    assert result.inventory.hardware[0].path_complete is True
    assert result.inventory.hardware[0].path.upstream_switch_name == "agg-sw"


def test_inventory_refresh_apply_persists_graph_updates(tmp_path):
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                        "hypervisor_ip": "10.0.0.20",
                        "vlan_range": {"start": 200, "end": 210},
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-3048",
                        "ip_address": "10.0.0.10",
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-3048",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                },
                "connections": [
                    {
                        "id": "edge-1-ge1-access",
                        "a": {"device_id": "edge-1-active", "interface": "GE1"},
                        "b": {"device_id": "access_sw", "interface": "Gi1/1"},
                        "role": "edge-access",
                    }
                ],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=StubLabNavigatorClient(),
    )

    device_ids = set(result.inventory.devices)
    assert "agg_sw" in device_ids
    assert "esxi_01" in device_ids
    assert result.inventory.hardware[0].auto_config_ready is True


def test_inventory_refresh_apply_updates_edge_access_connections_from_wiremap(tmp_path):
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                        "hypervisor_ip": "10.0.0.20",
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-3048",
                        "ip_address": "10.0.0.10",
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-3048",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                },
                "connections": [
                    {
                        "id": "ln-edge-1-old-wiremap",
                        "a": {"device_id": "edge-1-active", "interface": "GE1"},
                        "b": {"device_id": "access_sw", "interface": "gigabitethernet1/1"},
                        "role": "edge-access",
                        "notes": "Imported from Lab Navigator wiremap.",
                        "vlans": [200],
                        "tagged_vlans": [],
                        "untagged_vlan": 200,
                    }
                ],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=StubLabNavigatorClient(),
    )

    refreshed_ports = {port.logical_interface: port for port in result.inventory.hardware[0].ports}
    assert refreshed_ports["GE1"].switch_active_port == "gigabitethernet1/10"
    assert refreshed_ports["GE1"].switch_vlans == []
    assert refreshed_ports["GE1"].tagged_vlans == []
    assert refreshed_ports["GE1"].untagged_vlan is None
    connection_ids = {connection.id for connection in result.inventory.connections}
    assert "ln-edge-1-old-wiremap" not in connection_ids


def test_inventory_refresh_apply_preserves_existing_wiremap_links_on_partial_discovery(tmp_path):
    # GE2 names a device ("unknown-device") that LN cannot resolve — a genuine discovery gap.
    # GE3 has remote_device=None — LN says the port is unconnected, not a failure.
    class PartialRefreshStubClient:
        def close(self):
            return None

        def search(self, query):
            if query == "access-sw":
                return [{"id": 11, "name": "access-sw", "ip_address": "10.0.0.10", "device_type": "switch", "device_model": "Dell-3048"}]
            return []  # "unknown-device" resolves to nothing

        def get_wiremap(self, device_id):
            if device_id == 101:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/10",
                        },
                        {
                            "interface_name": "GE2",
                            "remote_device": "unknown-device",  # named but LN can't find it
                        },
                        {
                            "interface_name": "GE3",
                            "remote_device": None,  # LN says no connection — not a failure
                        },
                    ]
                }
            return {"connections": []}

    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-3048",
                        "ip_address": "10.0.0.10",
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-3048",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                },
                "connections": [
                    {
                        "id": "ln-edge-1-old-ge2-wiremap",
                        "a": {"device_id": "edge-1-active", "interface": "GE2"},
                        "b": {"device_id": "access_sw", "interface": "gigabitethernet1/2"},
                        "role": "edge-access",
                        "notes": "Imported from Lab Navigator wiremap.",
                    }
                ],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=PartialRefreshStubClient(),
    )

    connection_ids = {connection.id for connection in result.inventory.connections}
    assert "ln-edge-1-old-ge2-wiremap" in connection_ids
    assert result.summary.status == "partial"
    assert result.summary.preserved_connection_count == 1
    # GE2 (named device not found in LN) counts as unresolved; GE3 (null) does not
    assert result.summary.skipped_unresolved_remote_count == 1
    assert result.summary.targets[0].hardware_id == "edge-1"
    assert result.summary.targets[0].status == "partial"
    assert result.summary.targets[0].labels == ["unresolved interfaces: GE2"]
    warning_messages = [message.message for message in result.messages if message.level == "warning"]
    assert "Applied Lab Navigator inventory refresh with partial results." in warning_messages
    assert "Kept existing Lab Navigator connections where rediscovery did not return a replacement." in warning_messages
    # Per-device details are in target.labels, not duplicated as top-level messages
    assert not any("Connection discovery incomplete" in m for m in warning_messages)


def test_inventory_refresh_apply_ignores_traversed_switch_skips_when_root_edge_links_refresh(tmp_path):
    class SwitchNoiseStubClient:
        def close(self):
            return None

        def get_wiremap(self, device_id):
            if device_id == 101:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/10",
                        }
                    ]
                }
            if device_id == 11:
                return {
                    "connections": [
                        {"interface_name": "Gi1/1", "remote_device": None},
                        {"interface_name": "Gi1/2", "remote_device": None},
                        {"interface_name": "Gi1/3", "remote_device": None},
                    ]
                }
            return {"connections": []}

    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                    }
                },
                "connections": [],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=SwitchNoiseStubClient(),
    )

    assert result.summary.status == "success"
    assert result.summary.skipped_unresolved_remote_count == 0
    assert result.summary.targets[0].status == "success"
    assert all(message.level != "warning" for message in result.messages)


def test_inventory_refresh_apply_does_not_require_hypervisor_ip(tmp_path):
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-3048",
                        "ip_address": "10.0.0.10",
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-3048",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                },
                "connections": [
                    {
                        "id": "edge-1-ge1-access",
                        "a": {"device_id": "edge-1-active", "interface": "GE1"},
                        "b": {"device_id": "access_sw", "interface": "Gi1/1"},
                        "role": "edge-access",
                    }
                ],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=StubLabNavigatorClient(),
    )

    assert result.inventory.hardware[0].hypervisor_ip is None
    assert result.inventory.hardware[0].path_complete is False
    device_ids = set(result.inventory.devices)
    assert {"access_sw", "agg_sw", "esxi_01"} <= device_ids
    roles = {(connection.role, connection.a.device_id, connection.b.device_id) for connection in result.inventory.connections}
    assert ("switch-uplink", "access_sw", "agg_sw") in roles
    assert ("hypervisor-access", "agg_sw", "esxi_01") in roles


def test_inventory_refresh_apply_recovers_hidden_ha_group_from_devices(tmp_path):
    class HiddenHaStubClient:
        def close(self):
            return None

        def get_wiremap(self, device_id):
            if device_id == 101:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/10",
                        }
                    ]
                }
            if device_id == 102:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/20",
                        }
                    ]
                }
            return {"connections": []}

    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-ha-active": {
                        "id": "edge-ha-active",
                        "type": "edge",
                        "display_name": "Hidden HA Active",
                        "model": "edge7X0",
                        "model_suffix": "740",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-ha-hidden",
                        "ha_role": "active",
                    },
                    "edge-ha-standby": {
                        "id": "edge-ha-standby",
                        "type": "edge",
                        "display_name": "Hidden HA Standby",
                        "model": "edge7X0",
                        "model_suffix": "740",
                        "serial_number": "SERIAL2",
                        "lab_navigator_id": 102,
                        "ha_group_id": "edge-ha-hidden",
                        "ha_role": "standby",
                    }
                },
                "connections": [],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-ha-hidden"]),
        inventory_path=inventory_path,
        client=HiddenHaStubClient(),
    )

    hardware = next(item for item in result.inventory.hardware if item.id == "edge-ha-hidden")
    assert hardware.ha is True
    assert hardware.active_serial == "SERIAL1"
    assert hardware.standby_serial == "SERIAL2"
    ports = {port.logical_interface: port for port in hardware.ports}
    assert ports["GE1"].switch_active_port == "gigabitethernet1/10"
    assert ports["GE1"].switch_standby_port == "gigabitethernet1/20"


def test_inventory_refresh_apply_keeps_multiple_hidden_groups_that_share_switches(tmp_path):
    class SharedSwitchStubClient:
        def close(self):
            return None

        def search(self, query):
            if query == "access-sw":
                return [{"id": 11, "name": "access-sw", "ip_address": "10.0.0.10", "device_model": "Dell-3048", "device_type": "switch"}]
            if query == "agg-sw":
                return [{"id": 22, "name": "agg-sw", "ip_address": "10.0.0.11", "device_model": "Dell-4048", "device_type": "switch"}]
            if query == "esxi-01":
                return [{"id": 33, "name": "esxi-01", "ip_address": "10.0.0.20", "device_model": "ESXi", "device_type": "server"}]
            return []

        def get_wiremap(self, device_id):
            if device_id == 101:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/10",
                        }
                    ]
                }
            if device_id == 102:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/20",
                        }
                    ]
                }
            if device_id == 11:
                return {
                    "connections": [
                        {
                            "interface_name": "Te1/1",
                            "remote_device": "agg-sw",
                            "remote_interface": "Te1/49",
                        }
                    ]
                }
            if device_id == 22:
                return {
                    "connections": [
                        {
                            "interface_name": "Te1/49",
                            "remote_device": "access-sw",
                            "remote_interface": "Te1/1",
                        },
                        {
                            "interface_name": "Te1/50",
                            "remote_device": "esxi-01",
                            "remote_interface": "vmnic0",
                        },
                    ]
                }
            return {"connections": []}

    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1": {
                        "id": "edge-1",
                        "type": "edge",
                        "display_name": "Edge 1",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL1",
                        "lab_navigator_id": 101,
                    },
                    "edge-2": {
                        "id": "edge-2",
                        "type": "edge",
                        "display_name": "Edge 2",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "SERIAL2",
                        "lab_navigator_id": 102,
                    },
                },
                "connections": [],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1", "edge-2"]),
        inventory_path=inventory_path,
        client=SharedSwitchStubClient(),
    )

    hardware_ids = {item.id for item in result.inventory.hardware}
    assert {"edge-1", "edge-2"} <= hardware_ids

    ports_by_hardware = {item.id: {port.logical_interface: port for port in item.ports} for item in result.inventory.hardware}
    assert ports_by_hardware["edge-1"]["GE1"].switch_active_port == "gigabitethernet1/10"
    assert ports_by_hardware["edge-2"]["GE1"].switch_active_port == "gigabitethernet1/20"


def test_inventory_refresh_apply_preserves_unrelated_hardware_when_wiremap_ports_overlap(tmp_path):
    class OverlappingPortsStubClient:
        def close(self):
            return None

        def get_wiremap(self, device_id):
            if device_id == 201:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/20",
                        }
                    ]
                }
            if device_id == 202:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-3048",
                            },
                            "remote_interface_name": "Gi1/21",
                        }
                    ]
                }
            return {"connections": []}

    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-a-active": {
                        "id": "edge-a-active",
                        "type": "edge",
                        "display_name": "Edge A Active",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "A1",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-a",
                        "ha_role": "active",
                    },
                    "edge-a-standby": {
                        "id": "edge-a-standby",
                        "type": "edge",
                        "display_name": "Edge A Standby",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "A2",
                        "lab_navigator_id": 102,
                        "ha_group_id": "edge-a",
                        "ha_role": "standby",
                    },
                    "edge-b-active": {
                        "id": "edge-b-active",
                        "type": "edge",
                        "display_name": "Edge B Active",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "B1",
                        "lab_navigator_id": 201,
                        "ha_group_id": "edge-b",
                        "ha_role": "active",
                    },
                    "edge-b-standby": {
                        "id": "edge-b-standby",
                        "type": "edge",
                        "display_name": "Edge B Standby",
                        "model": "edge6X0",
                        "model_suffix": "680",
                        "serial_number": "B2",
                        "lab_navigator_id": 202,
                        "ha_group_id": "edge-b",
                        "ha_role": "standby",
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-3048",
                        "ip_address": "10.0.0.10",
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-3048",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                },
                "connections": [
                    {
                        "id": "edge-a-active-ge1",
                        "a": {"device_id": "edge-a-active", "interface": "GE1"},
                        "b": {"device_id": "access_sw", "interface": "gigabitethernet1/10"},
                        "role": "edge-access",
                        "notes": "Imported from Lab Navigator wiremap.",
                    },
                    {
                        "id": "edge-a-standby-ge1",
                        "a": {"device_id": "edge-a-standby", "interface": "GE1"},
                        "b": {"device_id": "access_sw", "interface": "gigabitethernet1/20"},
                        "role": "edge-access",
                        "notes": "Imported from Lab Navigator wiremap.",
                    },
                ],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-b"]),
        inventory_path=inventory_path,
        client=OverlappingPortsStubClient(),
    )

    hardware_by_id = {item.id: item for item in result.inventory.hardware}
    ports_a = {port.logical_interface: port for port in hardware_by_id["edge-a"].ports}
    ports_b = {port.logical_interface: port for port in hardware_by_id["edge-b"].ports}

    assert ports_a["GE1"].switch_active_port == "gigabitethernet1/10"
    assert ports_a["GE1"].switch_standby_port == "gigabitethernet1/20"
    assert ports_b["GE1"].switch_active_port is None
    assert ports_b["GE1"].switch_standby_port == "gigabitethernet1/21"
    assert ports_b["GE1"].port_warning == "GE1 has only a standby-member switch connection. Review interface mapping before generation."

    assert result.summary.status == "partial"
    assert result.summary.skipped_conflicting_endpoint_count == 1
    assert result.summary.targets[0].hardware_id == "edge-b"
    assert result.summary.targets[0].status == "partial"
    assert result.summary.targets[0].labels == [
        "conflicting switch ports preserved for other inventory hardware: GE1"
    ]
    warning_messages = [message.message for message in result.messages if message.level == "warning"]
    assert "Preserved existing inventory links where Lab Navigator reported overlapping switch ports." in warning_messages


def test_inventory_refresh_replaces_stale_switch_uplink_with_hypervisor_link(tmp_path):
    class RecabledHypervisorStubClient:
        def close(self):
            return None

        def get_wiremap(self, device_id):
            if device_id == 101:
                return {
                    "connections": [
                        {
                            "interface_name": "GE1",
                            "remote_device": {
                                "id": 11,
                                "name": "access-sw",
                                "ip_address": "10.0.0.10",
                                "device_type": "switch",
                                "device_model": "Dell-4148",
                            },
                            "remote_interface_name": "Gi1/10",
                        }
                    ]
                }
            if device_id == 11:
                return {
                    "connections": [
                        {
                            "interface_name": "Eth1/1/43",
                            "remote_device": {
                                "id": 865,
                                "name": "chn-rnd-srv-640-242",
                                "ip_address": "10.68.137.135",
                                "device_type": "server",
                                "device_model": "Dell-R640",
                            },
                            "remote_interface_name": "vmnic0",
                        }
                    ]
                }
            return {"connections": []}

    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(
        json.dumps(
            {
                "devices": {
                    "edge-1-active": {
                        "id": "edge-1-active",
                        "type": "edge",
                        "display_name": "chn-rnd-edge-3800-12",
                        "model": "edge3X00",
                        "serial_number": "16C10Q2",
                        "lab_navigator_id": 101,
                        "ha_group_id": "edge-1",
                        "ha_role": "active",
                    },
                    "access_sw": {
                        "id": "access_sw",
                        "type": "switch",
                        "display_name": "access-sw",
                        "model": "Dell-4148",
                        "ip_address": "10.0.0.10",
                        "lab_navigator_id": 11,
                        "switch_metadata": {
                            "name": "access-sw",
                            "model": "Dell-4148",
                            "connections": {"ip": "10.0.0.10", "port": None},
                            "credentials": {"username": "velocloud", "password": "N#1sdwan"},
                        },
                    },
                    "other_sw": {
                        "id": "other_sw",
                        "type": "switch",
                        "display_name": "other-sw",
                        "model": "Dell-3248",
                        "ip_address": "10.0.0.12",
                        "lab_navigator_id": 233,
                    },
                },
                "connections": [
                    {
                        "id": "stale-uplink",
                        "a": {"device_id": "other_sw", "interface": "eth1/1/49"},
                        "b": {"device_id": "access_sw", "interface": "eth1/1/43"},
                        "role": "switch-uplink",
                        "notes": "Imported from Lab Navigator wiremap.",
                    }
                ],
            }
        )
    )

    result = apply_inventory_refresh(
        InventoryRefreshRequest(hardware_ids=["edge-1"]),
        inventory_path=inventory_path,
        client=RecabledHypervisorStubClient(),
    )

    roles = {
        (connection.role, connection.a.device_id, connection.a.interface, connection.b.device_id, connection.b.interface)
        for connection in result.inventory.connections
    }
    hypervisor = next(device for device in result.inventory.devices.values() if device.ip_address == "10.68.137.135")
    assert ("switch-uplink", "other_sw", "eth1/1/49", "access_sw", "eth1/1/43") not in roles
    assert ("hypervisor-access", "access_sw", "eth1/1/43", hypervisor.id, "vmnic0") in roles
    assert result.summary.skipped_conflicting_endpoint_count == 0
    assert result.summary.status == "success"


def test_lab_navigator_client_allows_anonymous_reads():
    client = LabNavigatorClient(api_key="")
    try:
        assert "Authorization" not in client.client.headers
    finally:
        client.close()


def test_lab_navigator_client_uses_configured_ca_bundle(tmp_path, monkeypatch):
    captured: dict[str, object] = {}
    ca_bundle = tmp_path / "lab-navigator-ca.pem"
    ca_bundle.write_text("not-a-real-ca")
    expected_context = ssl.create_default_context()

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def close(self):
            return None

    def fake_create_default_context(*, cafile=None):
        captured["cafile"] = cafile
        return expected_context

    monkeypatch.setattr("app.discovery.ssl.create_default_context", fake_create_default_context)
    monkeypatch.setattr(httpx, "Client", FakeClient)

    client = LabNavigatorClient(ca_bundle=ca_bundle)
    try:
        verify = captured["verify"]
        assert verify is expected_context
        assert captured["cafile"] == str(ca_bundle)
    finally:
        client.close()


def test_lab_navigator_client_allows_tls_verification_override(monkeypatch):
    captured: dict[str, object] = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def close(self):
            return None

    monkeypatch.setattr(httpx, "Client", FakeClient)

    client = LabNavigatorClient(tls_verify=False)
    try:
        assert captured["verify"] is False
    finally:
        client.close()


def test_lab_navigator_client_reports_anonymous_auth_rejection():
    client = LabNavigatorClient(api_key="", base_url="https://lab-navigator.example.com")
    client.close()
    client.client = httpx.Client(
        base_url=client.base_url,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, request=request, json={"detail": "unauthorized"})
        ),
    )
    try:
        with pytest.raises(DiscoveryError, match="configure LN_PROD_API_KEY"):
            client.search("access-sw")
    finally:
        client.close()


def test_wiremap_connection_records_port_channel_members():
    local = InventoryDevice(id="access_sw", type="switch", display_name="access-sw", model="Dell-3048")
    remote = InventoryDevice(id="agg_sw", type="switch", display_name="agg-sw", model="DCS-7050SX3-48YC8")
    connection = _build_wiremap_connection(
        local,
        remote,
        {
            "interface_name": "Te1/49",
            "remote_interface_name": "Eth13",
            "interface_role": "port_channel_member",
            "parent_interface": "Po3",
            "remote_parent_interface": "Po3",
        },
    )

    assert connection is not None
    endpoints = {connection["a"]["device_id"]: connection["a"], connection["b"]["device_id"]: connection["b"]}
    assert endpoints["access_sw"]["interface"] == "tengigabitethernet1/49"
    assert endpoints["access_sw"]["port_channel"] == "port-channel3"
    assert endpoints["agg_sw"]["interface"] == "eth13"
    assert endpoints["agg_sw"]["port_channel"] == "port-channel3"
    assert connection["role"] == "switch-uplink"


def test_inventory_switch_device_marks_arista_as_eos():
    device = _inventory_switch_device("chn-rnd-sw-7050-1", "DCS-7050SX3-48YC8", "10.68.133.67", 912)
    assert device["switch_metadata"]["device_type"] == "ARISTA"
    assert device["switch_metadata"]["os_family"] == "eos"


@pytest.mark.parametrize("named_peer", [False, True])
def test_refresh_repairs_arista_model_from_sparse_wiremap_peer(tmp_path, named_peer):
    full_switch = {
        "id": 925,
        "name": "chn-rnd-sw-720-4",
        "device_type": "switch",
        "device_model": "Arista-CCS-720DP-24ZS-2F",
        "ip_address": "10.68.137.34",
    }
    peer = {key: value for key, value in full_switch.items() if key != "device_model"}
    old_switch = _inventory_switch_device(peer["name"], "", peer["ip_address"], 925)
    old_switch["switch_metadata"]["model"] = "Dell"
    old_switch["switch_metadata"]["credentials"] = {"username": "custom-user", "password": "custom-password"}
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(json.dumps({
        "devices": {
            "edge_722": {
                "id": "edge_722", "type": "edge", "display_name": "chn-rnd-edge-722-1",
                "model": "edge7X0", "model_suffix": "722", "serial_number": "SERIAL722",
                "lab_navigator_id": 887,
            },
            old_switch["id"]: old_switch,
        },
        "connections": [],
    }))
    inventory_lookups = []

    def handle(request):
        if request.url.path == "/api/search":
            assert request.url.params["q"] == peer["name"]
            return httpx.Response(200, json={"devices": [peer]})
        if request.url.path == "/api/inventory":
            inventory_lookups.append(json.loads(request.url.params["filters"]))
            return httpx.Response(200, json={"devices": [full_switch]})
        if request.url.path == "/api/device/887/wiremap":
            return httpx.Response(200, json={"connections": [
                {
                    "interface_name": f"GE{port + 1}",
                    "remote_device": peer["name"] if named_peer else peer,
                    "remote_interface_name": f"Eth{port}",
                }
                for port in (1, 2)
            ]})
        if request.url.path == "/api/device/925/wiremap":
            return httpx.Response(200, json={"device": full_switch, "connections": []})
        raise AssertionError(f"Unexpected request: {request.url}")

    client = LabNavigatorClient(api_key="", base_url="https://lab-navigator.example.com")
    client.client.close()
    client.client = httpx.Client(base_url=client.base_url, transport=httpx.MockTransport(handle))
    try:
        result = apply_inventory_refresh(
            InventoryRefreshRequest(hardware_ids=["edge_722"]),
            inventory_path=inventory_path,
            client=client,
        )
    finally:
        client.close()

    switch = result.inventory.devices[old_switch["id"]]
    assert switch.model == full_switch["device_model"]
    assert switch.switch_metadata.model == full_switch["device_model"]
    assert switch.switch_metadata.device_type == "ARISTA"
    assert switch.switch_metadata.os_family == "eos"
    assert switch.switch_metadata.credentials.username == "custom-user"
    assert switch.switch_metadata.credentials.password == "custom-password"
    assert len(result.inventory.connections) == 2
    assert inventory_lookups == [[]]
    saved = json.loads(inventory_path.read_text())["devices"][old_switch["id"]]
    assert saved["model"] == full_switch["device_model"]
    assert saved["switch_metadata"]["os_family"] == "eos"

    from app.switch_config import _assert_supported_switch

    _assert_supported_switch(switch)


@pytest.mark.parametrize("model_key", ["device_model", "display_model"])
def test_wiremap_peer_with_model_does_not_need_inventory_lookup(model_key):
    peer = {"id": 925, "name": "chn-rnd-sw-720-4", model_key: "Arista-CCS-720DP-24ZS-2F"}
    assert _resolve_wiremap_remote_device(object(), {"remote_device": peer}) == peer


@pytest.mark.parametrize("metadata_only", [False, True])
def test_failed_peer_lookup_preserves_known_switch_model(metadata_only, caplog):
    class UnavailableInventoryClient:
        def get_inventory_device(self, device_id):
            raise DiscoveryError("Inventory unavailable")

    peer = {"id": 925, "name": "chn-rnd-sw-720-4", "ip_address": "10.68.137.34"}
    existing = InventoryDevice.model_validate(
        _inventory_switch_device(peer["name"], "Arista-CCS-720DP-24ZS-2F", peer["ip_address"], 925)
    )
    if metadata_only:
        existing.model = ""
    else:
        existing.switch_metadata.model = "Dell"
        existing.switch_metadata.device_type = "DELL"
        existing.switch_metadata.os_family = None
    resolved = _resolve_wiremap_remote_device(UnavailableInventoryClient(), {"remote_device": peer})
    assert resolved == peer
    device = _inventory_switch_device(
        resolved["name"], "", resolved["ip_address"], resolved["id"], existing=existing,
    )
    assert device["model"] == "Arista-CCS-720DP-24ZS-2F"
    assert device["switch_metadata"]["model"] == device["model"]
    assert device["switch_metadata"]["device_type"] == "ARISTA"
    assert device["switch_metadata"]["os_family"] == "eos"
    assert "Could not fetch model for wiremap peer lab_navigator_id=925" in caplog.text
