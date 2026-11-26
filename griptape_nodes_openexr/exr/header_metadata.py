"""Fixed Read EXR outputs for the header metadata exposed by Load EXR."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import TYPE_CHECKING, NamedTuple

from griptape_nodes_openexr.exr.exr_types import _convert_attribute_value

if TYPE_CHECKING:
    from griptape_nodes.exe_types.core_types import Parameter

    from griptape_nodes_openexr.exr.exr_types import EXRHeader, WindowCoordinates


class _Output(NamedTuple):
    name: str
    label: str
    default: str | float
    tooltip: str


_OUTPUTS = (
    _Output("compression", "Compression", "", "Compression used by the selected part."),
    _Output("storage_type", "Storage Type", "", "Storage type of the selected part."),
    _Output("pixel_aspect_ratio", "Pixel Aspect Ratio", 1.0, "Pixel width divided by pixel height."),
    _Output("data_window", "Data Window", "", "Bounds of the source pixel data."),
    _Output("display_window", "Display Window", "", "Intended bounds for display."),
    _Output("time_code", "Time Code", "", "Editorial time code (HH:MM:SS:FF), if present."),
    _Output("software", "Software", "", "Authoring application, if present."),
    _Output("owner", "Owner", "", "Asset owner, if present."),
    _Output("chromaticities", "Chromaticities", "", "Colour primaries and white point as JSON, if present."),
    _Output("custom_attributes", "Custom Attributes", "{}", "Non-standard header attributes as JSON."),
)


def header_metadata_parameters() -> list[Parameter]:
    """Build fixed, read-only ports that are available during workflow restoration."""
    from griptape_nodes.exe_types.core_types import Parameter, ParameterMode

    return [
        Parameter(
            name=output.name,
            display_name=output.label,
            type="str" if isinstance(output.default, str) else "float",
            default_value=output.default,
            tooltip=output.tooltip,
            allowed_modes={ParameterMode.OUTPUT},
            settable=False,
        )
        for output in _OUTPUTS
    ]


def _format_window(window: WindowCoordinates) -> str:
    return f"{window.xmin},{window.ymin} - {window.xmax},{window.ymax}"


def _normalise_json_value(value: object) -> object:
    if isinstance(value, dict):
        return {key: _normalise_json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_normalise_json_value(item) for item in value]
    return _convert_attribute_value(value)


def header_metadata_values(header: EXRHeader | None) -> dict[str, str | float]:
    """Project a selected header onto the fixed ports, or clear them to their defaults."""
    if header is None:
        return {output.name: output.default for output in _OUTPUTS}
    chromaticities = header.chromaticities
    return {
        "compression": header.compression.value,
        "storage_type": header.storage_type.value,
        "pixel_aspect_ratio": header.pixel_aspect_ratio,
        "data_window": _format_window(header.data_window),
        "display_window": _format_window(header.display_window),
        "time_code": header.time_code or "",
        "software": header.software or "",
        "owner": header.owner or "",
        "chromaticities": (
            json.dumps(_normalise_json_value(asdict(chromaticities)), allow_nan=False) if chromaticities else ""
        ),
        "custom_attributes": json.dumps(_normalise_json_value(header.custom), indent=2, allow_nan=False),
    }
