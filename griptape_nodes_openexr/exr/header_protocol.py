"""Private, versioned wire format for the one-shot EXR header worker."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

from griptape_nodes_openexr.exr.exr_types import (
    Chromaticities,
    CompressionType,
    EXRChannelInfo,
    EXRData,
    EXRHeader,
    EXRPart,
    LevelModeType,
    LevelRoundingModeType,
    LineOrderType,
    PixelType,
    StorageType,
    TileDescription,
    WindowCoordinates,
)
from griptape_nodes_openexr.exr.header_metadata import header_metadata_values

_VERSION = 1


@dataclass(frozen=True)
class HeaderRead:
    data: EXRData
    metadata: tuple[dict[str, str | float], ...]


def _json_default(value: Any) -> Any:
    # Window coordinates can contain NumPy integers from the binding.
    if hasattr(value, "item"):
        return value.item()
    raise TypeError(f"Unsupported EXR header value: {type(value).__name__}")


def encode_header(data: EXRData) -> str:
    return json.dumps(
        {
            "version": _VERSION,
            "parts": asdict(data)["parts"],
            "metadata": [header_metadata_values(p.header) for p in data.parts],
        },
        default=_json_default,
        separators=(",", ":"),
    )


def _decode_header(header: dict[str, Any]) -> EXRHeader:
    header["compression"] = CompressionType(header["compression"])
    header["line_order"] = LineOrderType(header["line_order"])
    header["storage_type"] = StorageType(header["storage_type"])
    header["data_window"] = WindowCoordinates(*header["data_window"])
    header["display_window"] = WindowCoordinates(*header["display_window"])
    header["screen_window_center"] = tuple(header["screen_window_center"])
    tiles = header["tile_description"]
    if tiles is not None:
        tiles["level_mode"] = LevelModeType(tiles["level_mode"])
        tiles["rounding_mode"] = LevelRoundingModeType(tiles["rounding_mode"])
        header["tile_description"] = TileDescription(**tiles)
    if header["chromaticities"] is not None:
        header["chromaticities"] = Chromaticities(**header["chromaticities"])
    return EXRHeader(**header)


def _decode_parts(parts: list[dict[str, Any]]) -> list[EXRPart]:
    result = []
    for part in parts:
        part["header"] = _decode_header(part["header"])
        channels = part["channels"]
        for channel in channels:
            channel["pixel_type"] = PixelType(channel["pixel_type"])
        part["channels"] = [EXRChannelInfo(**channel) for channel in channels]
        result.append(EXRPart(**part))
    return result


def decode_header(payload: bytes) -> HeaderRead:
    try:
        response = json.loads(payload)
        if not isinstance(response, dict) or response.get("version") != _VERSION:
            raise ValueError("Unknown header worker protocol version")
        parts = _decode_parts(response["parts"])
        metadata = tuple(response["metadata"])
        if not parts or len(parts) != len(metadata):
            raise ValueError("Header worker returned inconsistent part counts")
        return HeaderRead(EXRData(parts), metadata)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError(f"Invalid EXR header worker response: {error}") from error
