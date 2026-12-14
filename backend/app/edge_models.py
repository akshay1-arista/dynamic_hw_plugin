from __future__ import annotations

import re


def _normalize_key(value: str) -> str:
    return re.sub(r"[\s_]+", "-", value.strip().lower())


SUPPORTED_EDGE_MODELS = (
    "edge500",
    "edge5X0",
    "edge510",
    "edge510lte",
    "edge840",
    "edge1000",
    "edge2000",
    "edge3400",
    "edge3800",
    "edge3810",
    "virtual",
    "edge540",
    "edge520",
    "edge520-v",
    "edge610",
    "edge610lte",
    "edge620",
    "aliyun",
    "edge640",
    "edge680",
    "edge6X0",
    "edge3X00",
    "edge3X10",
    "edge710",
    "edge720",
    "edge740",
    "edge7X0",
    "edge4100",
    "edge5100",
)

_CANONICAL_MODELS = {_normalize_key(model): model for model in SUPPORTED_EDGE_MODELS}
_LAB_NAVIGATOR_MODEL_ALIASES = {
    "3400": ("edge3X00", "3400"),
    "3800": ("edge3X00", "3800"),
    "3810": ("edge3X10", "3810"),
    "500": ("edge500", "500"),
    "510": ("edge510", "510"),
    "510lte": ("edge510lte", "510lte"),
    "520": ("edge5X0", "520"),
    "520-v": ("edge520-v", "520-v"),
    "540": ("edge5X0", "540"),
    "610": ("edge6X0", "610"),
    "610lte": ("edge610lte", "610lte"),
    "620": ("edge6X0", "620"),
    "640": ("edge6X0", "640"),
    "680": ("edge6X0", "680"),
    "710": ("edge710", "710"),
    "7105g": ("edge710", "7105g"),
    "720": ("edge7X0", "720"),
    "722": ("edge7X0", "722"),
    "730": ("edge7X0", "730"),
    "740": ("edge7X0", "740"),
    "742": ("edge7X0", "742"),
    "840": ("edge840", "840"),
    "1000": ("edge1000", "1000"),
    # Hapy's edge2000 topology model selects the edge1000qat platform.
    "1000qat": ("edge2000", "1000qat"),
    "2000": ("edge2000", "2000"),
    "4100": ("edge4100", "4100"),
    "5100": ("edge5100", "5100"),
    "virtual": ("virtual", None),
    "aliyun": ("aliyun", None),
}


def normalize_edge_model(
    model: str | None,
    model_suffix: str | None = None,
) -> tuple[str | None, str | None]:
    if not model:
        return None, model_suffix

    key = _normalize_key(model)
    canonical = _CANONICAL_MODELS.get(key)
    if canonical:
        return canonical, model_suffix or extract_edge_model_suffix(model)

    key = key.removeprefix("velocloud-")
    alias = _LAB_NAVIGATOR_MODEL_ALIASES.get(key.removeprefix("edge"))
    if alias:
        canonical_model, default_suffix = alias
        return canonical_model, model_suffix or default_suffix
    return _CANONICAL_MODELS.get(key, model), model_suffix or extract_edge_model_suffix(model)


def normalize_lab_navigator_edge_model(
    device_model: str | None,
    display_model: str | None,
) -> tuple[str | None, str | None]:
    display, display_suffix = normalize_edge_model(display_model)
    if display in SUPPORTED_EDGE_MODELS:
        return display, display_suffix

    model, suffix = normalize_edge_model(device_model)
    if model in SUPPORTED_EDGE_MODELS:
        return model, display_suffix or suffix

    return (display, display_suffix) if display else (model, suffix)


_KNOWN_EDGE_INTERFACES = {
    ("edge6X0", "610"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "SFP1", "SFP2"),
    ("edge6X0", "620"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "SFP1", "SFP2"),
    ("edge6X0", "640"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "SFP1", "SFP2"),
    ("edge6X0", "680"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "SFP1", "SFP2"),
    ("edge7X0", "720"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "SFP1", "SFP2"),
    ("edge7X0", "740"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "SFP1", "SFP2"),
    ("edge3X00", "3400"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "GE7", "GE8"),
    ("edge3X00", "3800"): ("GE1", "GE2", "GE3", "GE4", "GE5", "GE6", "GE7", "GE8"),
}


def known_edge_interfaces(model: str | None, model_suffix: str | None = None) -> tuple[str, ...]:
    normalized_model, normalized_suffix = normalize_edge_model(model, model_suffix)
    if not normalized_model:
        return ()
    return _KNOWN_EDGE_INTERFACES.get((normalized_model, normalized_suffix or ""), ())


def extract_edge_model_suffix(model: str | None) -> str | None:
    if not model:
        return None
    match = re.search(r"(\d+(?:[a-z0-9-]*[a-z0-9])?)", model.lower())
    return match.group(1) if match else None
