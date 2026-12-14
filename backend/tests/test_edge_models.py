import pytest

from app.edge_models import normalize_edge_model, normalize_lab_navigator_edge_model
from app.inventory import build_inventory


def test_normalize_edge_model_maps_velocloud_7105g_to_supported_edge710():
    model, suffix = normalize_edge_model("VeloCloud-7105g")

    assert model == "edge710"
    assert suffix == "7105g"


def test_normalize_edge_model_maps_velocloud_family_to_supported_model():
    assert normalize_edge_model("VeloCloud-edge7x0") == ("edge7X0", "7x0")
    assert normalize_edge_model("VeloCloud-edge7x0", "742") == ("edge7X0", "742")


@pytest.mark.parametrize(
    ("model", "skus"),
    [
        ("edge500", ("500",)),
        ("edge510", ("510",)),
        ("edge510lte", ("510lte",)),
        ("edge5X0", ("520", "540")),
        ("edge6X0", ("610", "620", "640", "680")),
        ("edge610lte", ("610lte",)),
        ("edge710", ("710", "7105g")),
        ("edge7X0", ("720", "722", "730", "740", "742")),
        ("edge840", ("840",)),
        ("edge1000", ("1000",)),
        ("edge2000", ("1000qat", "2000")),
        ("edge3X00", ("3400", "3800")),
        ("edge3X10", ("3810",)),
        ("edge4100", ("4100",)),
        ("edge5100", ("5100",)),
    ],
)
def test_lab_navigator_edge_skus_map_to_hapy_models(model, skus):
    for sku in skus:
        assert normalize_lab_navigator_edge_model(f"VeloCloud-{model}", f"VeloCloud-{sku}") == (model, sku)
        assert normalize_lab_navigator_edge_model(f"VeloCloud-edge{sku}", None) == (model, sku)
        assert normalize_lab_navigator_edge_model(None, f"VeloCloud-{sku}") == (model, sku)


def test_lab_navigator_model_can_use_a_supported_family_with_a_new_sku():
    assert normalize_lab_navigator_edge_model("VeloCloud-edge7x0", "VeloCloud-744") == ("edge7X0", "744")
    assert normalize_lab_navigator_edge_model("VeloCloud-virtual", "VeloCloud-virtual") == ("virtual", None)


@pytest.mark.parametrize("model", ["VeloCloud-515", "VeloCloud-me6200", "VeloCloud-4630", "VEP1445", "VEP1485"])
def test_lab_navigator_models_without_hapy_equivalents_keep_their_label(model):
    assert normalize_lab_navigator_edge_model(model, model)[0] == model


def test_build_inventory_normalizes_unsupported_edge_models_from_saved_inventory():
    inventory = build_inventory(
        {
            "edge-7105g": {
                "id": "edge-7105g",
                "type": "edge",
                "display_name": "Edge 7105g",
                "model": "VeloCloud-7105g",
                "model_suffix": "7105g",
                "serial_number": "SERIAL7105G",
            },
            "switch-1": {
                "id": "switch-1",
                "type": "switch",
                "display_name": "switch1",
                "model": "Dell-3048",
                "ip_address": "10.0.0.1",
            },
        },
        [
            {
                "id": "edge-7105g-ge1",
                "a": {"device_id": "edge-7105g", "interface": "GE1"},
                "b": {"device_id": "switch-1", "interface": "Gi1/1"},
                "vlans": [101],
                "tagged_vlans": [],
                "untagged_vlan": 101,
                "role": "edge-access",
            }
        ],
    )

    device = inventory.devices["edge-7105g"]
    hardware = inventory.hardware[0]

    assert device.model == "edge710"
    assert device.model_suffix == "7105g"
    assert hardware.model == "edge710"
    assert hardware.model_suffix == "7105g"
