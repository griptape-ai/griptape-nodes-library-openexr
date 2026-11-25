"""color_mode defaults and visibility, shared by every node with colour management controls."""

from __future__ import annotations

from unittest.mock import MagicMock, create_autospec, patch

import pytest
from griptape_nodes.node_library.library_registry import Library, LibraryRegistry

from griptape_nodes_openexr.exr.colour.ocio_helpers import (
    COLOR_MODE_BASIC,
    COLOR_MODE_OCIO,
    find_colorspace_transform_request_type,
    read_tone_mapping,
)
from griptape_nodes_openexr.exr.colour.tone_mapping import (
    TONE_ACES2065_SRGB,
    TONE_ACESCG_REC709,
    TONE_ACESCG_SRGB,
    TONE_CHOICES,
    TONE_DEFAULT,
    TONE_REC709,
    TONE_REC1886,
    TONE_SRGB,
)
from griptape_nodes_openexr.nodes.display_exr_channel import DisplayEXRChannel
from griptape_nodes_openexr.nodes.display_exr_part import DisplayEXRPart
from griptape_nodes_openexr.nodes.exr_sequence_to_preview import EXRSequenceToPreview
from griptape_nodes_openexr.nodes.read_exr import ReadEXR

_OCIO_MODULE = "griptape_nodes_openexr.exr.colour.ocio_helpers"

_NODE_TYPES = [ReadEXR, DisplayEXRPart, DisplayEXRChannel, EXRSequenceToPreview]


def test_ocio_available_fixture_is_visible_to_the_handler_lookup() -> None:
    # Guards the guard: if this fails, the ocio_available=True cases below no longer exercise an
    # environment where OCIO is detectable.
    with patch(f"{_OCIO_MODULE}.LibraryRegistry", _registry_with_ocio_handler()):
        found = find_colorspace_transform_request_type()

    assert found is not None
    assert found.__name__ == "ColorspaceTransformRequest"


@pytest.mark.parametrize("node_type", _NODE_TYPES)
@pytest.mark.parametrize("ocio_available", [False, True], ids=["ocio-missing", "ocio-found"])
class TestColorModeDefaults:
    def test_new_node_defaults_to_basic(self, node_type: type, ocio_available: bool) -> None:
        node = _make_node(node_type, ocio_available=ocio_available)

        assert node.get_parameter_by_name("color_mode").default_value == COLOR_MODE_BASIC
        assert node.get_parameter_value("color_mode") == COLOR_MODE_BASIC

    def test_new_node_shows_basic_controls(self, node_type: type, ocio_available: bool) -> None:
        node = _make_node(node_type, ocio_available=ocio_available)

        _assert_visibility(node, ocio_active=False)
        assert "_color_mode" not in node.metadata

    def test_live_switches_update_visibility_and_metadata(self, node_type: type, ocio_available: bool) -> None:
        node = _make_node(node_type, ocio_available=ocio_available)

        node.set_parameter_value("color_mode", COLOR_MODE_OCIO)

        assert node.get_parameter_value("color_mode") == COLOR_MODE_OCIO
        assert node.metadata["_color_mode"] == COLOR_MODE_OCIO
        _assert_visibility(node, ocio_active=True)

        node.set_parameter_value("color_mode", COLOR_MODE_BASIC)

        assert node.get_parameter_value("color_mode") == COLOR_MODE_BASIC
        assert node.metadata["_color_mode"] == COLOR_MODE_BASIC
        _assert_visibility(node, ocio_active=False)

    def test_exposure_edit_preserves_colour_state(self, node_type: type, ocio_available: bool) -> None:
        node = _make_node(node_type, ocio_available=ocio_available, metadata={"_color_mode": COLOR_MODE_OCIO})

        node.set_parameter_value("exposure", 1.0)

        assert node.metadata["_color_mode"] == COLOR_MODE_OCIO
        _assert_visibility(node, ocio_active=True)

    def test_restored_ocio_value_without_metadata_shows_ocio_controls(
        self, node_type: type, ocio_available: bool
    ) -> None:
        # A workflow saved while 'ocio' was the default stores the value but no "_color_mode"
        # metadata, and the engine restores the value with initial_setup=True.
        node = _make_node(node_type, ocio_available=ocio_available)

        node.set_parameter_value("color_mode", COLOR_MODE_OCIO, initial_setup=True)

        assert node.get_parameter_value("color_mode") == COLOR_MODE_OCIO
        assert "_color_mode" not in node.metadata
        _assert_visibility(node, ocio_active=True)

    def test_restored_basic_value_shows_basic_controls(self, node_type: type, ocio_available: bool) -> None:
        node = _make_node(node_type, ocio_available=ocio_available, metadata={"_color_mode": COLOR_MODE_OCIO})

        node.set_parameter_value("color_mode", COLOR_MODE_BASIC, initial_setup=True)

        assert node.get_parameter_value("color_mode") == COLOR_MODE_BASIC
        assert node.metadata["_color_mode"] == COLOR_MODE_OCIO
        _assert_visibility(node, ocio_active=False)

    @pytest.mark.parametrize("saved_mode", [COLOR_MODE_BASIC, COLOR_MODE_OCIO])
    def test_saved_metadata_seeds_visibility_only(self, node_type: type, ocio_available: bool, saved_mode: str) -> None:
        node = _make_node(node_type, ocio_available=ocio_available, metadata={"_color_mode": saved_mode})

        assert node.get_parameter_value("color_mode") == COLOR_MODE_BASIC
        assert node.metadata["_color_mode"] == saved_mode
        _assert_visibility(node, ocio_active=saved_mode == COLOR_MODE_OCIO)

    def test_icc_toggle_is_available_for_images_only(self, node_type: type, ocio_available: bool) -> None:
        node = _make_node(node_type, ocio_available=ocio_available)

        toggle = node.get_parameter_by_name("embed_color_profile")
        if node_type is EXRSequenceToPreview:
            assert toggle is None
        else:
            assert toggle is not None
            assert toggle.default_value is False


@pytest.mark.parametrize("node_type", _NODE_TYPES)
def test_colour_mode_tooltips_use_shared_wording(node_type: type) -> None:
    node = _make_node(node_type, ocio_available=False)
    mode = node.get_parameter_by_name("color_mode")
    params = node.get_parameter_by_name("color_params")

    assert mode is not None
    assert params is not None
    assert mode.tooltip == "'basic' uses local tone mapping; 'ocio' uses the connected OCIOColorParamsArtifact."
    assert (
        params.tooltip
        == "OCIO color parameters (source colorspace, display, view). Required when color_mode is 'ocio'."
    )


def test_read_exr_keeps_colour_controls_with_exposure() -> None:
    node = _make_node(ReadEXR, ocio_available=False)
    group = node.get_group_by_name_or_element_id("Color Management")

    assert group is not None
    assert [child.name for child in group.children] == [
        "exposure",
        "color_mode",
        "tone_mapping",
        "color_params",
        "embed_color_profile",
    ]


@pytest.mark.parametrize("node_type", _NODE_TYPES)
class TestToneMappingChoices:
    """Every node with basic mode offers the same display transforms."""

    def test_offers_every_choice_including_aces(self, node_type: type) -> None:
        node = _make_node(node_type, ocio_available=False)

        assert _tone_choices(node) == TONE_CHOICES
        assert {TONE_ACESCG_SRGB, TONE_ACESCG_REC709, TONE_ACES2065_SRGB} <= set(_tone_choices(node))

    def test_profile_tooltip_explains_viewer_defaults_for_untagged_images(self, node_type: type) -> None:
        node = _make_node(node_type, ocio_available=False)
        parameter = node.get_parameter_by_name("embed_color_profile")
        if parameter is None:
            return
        tooltip = parameter.tooltip

        assert "viewer uses its default colour interpretation" in tooltip
        assert "If that default is sRGB" in tooltip
        assert "viewers read it as sRGB" not in tooltip

    def test_tooltip_explains_input_primaries_and_clipping_without_nuke_comparison(self, node_type: type) -> None:
        node = _make_node(node_type, ocio_available=False)
        tooltip = node.get_parameter_by_name("tone_mapping").tooltip

        assert "scene-linear RGB with Rec.709/sRGB primaries" in tooltip
        assert "Values above 1.0 clip" in tooltip
        assert "Nuke" not in tooltip

    @pytest.mark.parametrize("tone", TONE_CHOICES)
    def test_saved_choice_is_restored_unchanged(self, node_type: type, tone: str) -> None:
        # Saved values come back with initial_setup=True; existing names must keep loading as-is.
        node = _make_node(node_type, ocio_available=False)

        node.set_parameter_value("tone_mapping", tone, initial_setup=True)

        assert node.get_parameter_value("tone_mapping") == tone

    @pytest.mark.parametrize(
        ("earlier", "current"),
        [("sRGB", TONE_SRGB), ("rec709", TONE_REC709), ("rec1886", TONE_REC1886)],
    )
    def test_saved_earlier_name_loads_as_current_choice(self, node_type: type, earlier: str, current: str) -> None:
        node = _make_node(node_type, ocio_available=False)

        node.set_parameter_value("tone_mapping", earlier, initial_setup=True)

        assert node.get_parameter_value("tone_mapping") == current

    @pytest.mark.parametrize(
        ("spelling", "canonical"),
        [("acescg to srgb", TONE_ACESCG_SRGB), ("RAW", "raw"), ("LINEAR SRGB TO REC709", TONE_REC709)],
    )
    def test_mixed_case_input_normalises_to_canonical_choice(
        self, node_type: type, spelling: str, canonical: str
    ) -> None:
        node = _make_node(node_type, ocio_available=False)

        node.set_parameter_value("tone_mapping", spelling)

        assert node.get_parameter_value("tone_mapping") == canonical
        assert read_tone_mapping(node, node.get_parameter_by_name("tone_mapping")) == canonical

    @pytest.mark.parametrize("empty", [None, ""])
    def test_empty_tone_mapping_defaults_to_canonical_default(self, node_type: type, empty: str | None) -> None:
        node = _make_node(node_type, ocio_available=False)

        node.set_parameter_value("tone_mapping", empty)

        assert node.get_parameter_value("tone_mapping") == TONE_DEFAULT
        assert read_tone_mapping(node, node.get_parameter_by_name("tone_mapping")) == TONE_DEFAULT


def _registry_with_ocio_handler() -> MagicMock:
    """A LibraryRegistry stand-in whose only library registers a ColorspaceTransformRequest handler."""
    request_type = MagicMock()
    request_type.__name__ = "ColorspaceTransformRequest"
    library = create_autospec(Library, instance=True)
    library.get_registered_request_handler_types.return_value = [request_type]
    registry = create_autospec(LibraryRegistry)
    registry.list_libraries.return_value = ["OpenColorIO Library"]
    registry.get_library.return_value = library
    return registry


def _make_node(node_type: type, *, ocio_available: bool, metadata: dict | None = None):
    # Patch the registry the lookup reads, not the lookup itself. Any code path that asks whether
    # OCIO is available during construction then sees a handler, so a default that depends on it
    # would change the outcome of the ocio_available=True cases.
    registry = _registry_with_ocio_handler()
    if not ocio_available:
        registry.list_libraries.return_value = []
    with patch(f"{_OCIO_MODULE}.LibraryRegistry", registry):
        return node_type("test_node", metadata=metadata)


def _hidden(node, name: str) -> bool:
    parameter = node.get_parameter_by_name(name)
    assert parameter is not None, name
    return bool(parameter.ui_options.get("hide", False))


def _assert_visibility(node, *, ocio_active: bool) -> None:
    assert _hidden(node, "tone_mapping") is ocio_active
    assert _hidden(node, "color_params") is not ocio_active
    if node.get_parameter_by_name("embed_color_profile") is not None:
        assert _hidden(node, "embed_color_profile") is ocio_active


def _tone_choices(node) -> list[str]:
    from griptape_nodes.traits.options import Options

    parameter = node.get_parameter_by_name("tone_mapping")
    return [trait.choices for trait in parameter.find_elements_by_type(Options)][0]
