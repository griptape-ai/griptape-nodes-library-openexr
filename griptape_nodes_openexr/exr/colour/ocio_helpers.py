"""Dispatch colour management requests to loaded OCIO libraries without importing them."""

from __future__ import annotations

import logging
from typing import Protocol

import numpy as np
from griptape_nodes.exe_types.core_types import Parameter
from griptape_nodes.exe_types.node_types import BaseNode
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.node_library.library_registry import LibraryRegistry
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

from griptape_nodes_openexr.exr.colour.tone_mapping import (
    apply_tone_mapping,
    normalise_tone_mapping_parameter,
    validate_tone_mapping,
)

logger = logging.getLogger("griptape_nodes")

COLOR_MODE_BASIC = "basic"
COLOR_MODE_OCIO = "ocio"


class ColorParamsProtocol(Protocol):
    source_colorspace: str
    display: str
    view: str
    config_path: str | None


_cached_request_type: type | None = None


def reset_colorspace_transform_request_type_cache() -> None:
    """Clear the cached ColorspaceTransformRequest type.

    Call when a library is unloaded or replaced at runtime. Newly loaded
    libraries are discovered automatically because misses are never cached.
    """
    global _cached_request_type  # noqa: PLW0603
    _cached_request_type = None


def find_colorspace_transform_request_type() -> type | None:
    """Find ColorspaceTransformRequest in the loaded libraries without importing them.

    Cache a discovered handler to avoid scanning the registry for each sequence
    frame. Misses are not cached, so libraries loaded later can still be found.
    """
    global _cached_request_type  # noqa: PLW0603
    if _cached_request_type is not None:
        return _cached_request_type

    try:
        for lib_name in LibraryRegistry.list_libraries():
            library = LibraryRegistry.get_library(lib_name)
            for req_type in library.get_registered_request_handler_types():  # type: ignore[attr-defined]
                if req_type.__name__ == "ColorspaceTransformRequest":
                    logger.debug("OCIO: found ColorspaceTransformRequest handler in library %r", lib_name)
                    _cached_request_type = req_type
                    return req_type
        logger.debug("OCIO: ColorspaceTransformRequest handler not found in any loaded library")
    except Exception:
        logger.warning("OCIO: error scanning LibraryRegistry for ColorspaceTransformRequest", exc_info=True)
    return None


def apply_color_management(
    rgb: np.ndarray,
    color_params: ColorParamsProtocol | None,
    tone_mapping: str,
) -> tuple[np.ndarray, str]:
    if color_params is not None:
        try:
            source_colorspace: str = color_params.source_colorspace
            display: str = color_params.display
            view: str = color_params.view
            config_path: str | None = color_params.config_path
        except AttributeError as e:
            msg = f"color_params is missing a required attribute (source_colorspace, display, view, config_path): {e}"
            raise ValueError(msg) from e

        req_type = find_colorspace_transform_request_type()
        if req_type is None:
            msg = (
                f"OCIO transform requested (source={source_colorspace!r}, display={display!r}, view={view!r}) "
                "but the OpenColorIO library is not loaded. Load the library or switch to 'basic' mode."
            )
            raise ValueError(msg)

        try:
            req = req_type(
                pixels=rgb,
                source_colorspace=source_colorspace,
                display=display,
                view=view,
                config_path=config_path,
            )
            result = GriptapeNodes.handle_request(req)
        except TypeError as e:
            msg = f"OCIO transform failed — {e}"
            raise ValueError(msg) from e

        if not result.succeeded():
            msg = f"OCIO transform failed — {result.result_details}"
            raise ValueError(msg)

        logger.debug("OCIO: transform succeeded (%s→%s/%s)", source_colorspace, display, view)
        return result.pixels, f"ocio:{source_colorspace}→{display}/{view}"  # type: ignore[attr-defined]

    canonical = validate_tone_mapping(tone_mapping)
    return apply_tone_mapping(rgb, canonical), canonical


def read_tone_mapping(node: BaseNode, tone_mapping_param: ParameterString) -> str:
    """Read and canonicalise a node's `tone_mapping` parameter, defaulting when empty."""
    raw = node.get_parameter_value(tone_mapping_param.name)
    return normalise_tone_mapping_parameter(str(raw) if raw is not None else "")


def read_color_settings(
    node: BaseNode,
    color_mode_param: ParameterString,
    tone_mapping_param: ParameterString,
    color_params_param: Parameter,
) -> tuple[str, str, ColorParamsProtocol | None]:
    """Read execution colour settings and validate basic mode before source I/O.

    OCIO ignores the hidden tone mapping value and requires a connected artifact.
    Call inside the node's failure-handling block.
    """
    color_mode = str(node.get_parameter_value(color_mode_param.name) or COLOR_MODE_BASIC)
    tone_mapping = read_tone_mapping(node, tone_mapping_param)
    color_params: ColorParamsProtocol | None = None
    if color_mode == COLOR_MODE_OCIO:
        color_params = node.get_parameter_value(color_params_param.name)  # type: ignore[assignment]
        if color_params is None:
            raise ValueError("OCIO mode requires a connected color_params artifact.")
    else:
        tone_mapping = validate_tone_mapping(tone_mapping)
    return color_mode, tone_mapping, color_params
