"""ReadEXR node - load an EXR file or frame sequence and render one frame."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from griptape.artifacts import ImageUrlArtifact
from griptape_nodes.common.macro_parser import MacroSyntaxError, ParsedMacro
from griptape_nodes.common.sequences import Sequence, SequenceEntry
from griptape_nodes.exe_types.core_types import (
    NodeMessageResult,
    Parameter,
    ParameterGroup,
    ParameterMode,
)
from griptape_nodes.exe_types.param_components.project_file_parameter import ProjectFileParameter
from griptape_nodes.exe_types.param_types.parameter_button import ParameterButton
from griptape_nodes.exe_types.param_types.parameter_float import ParameterFloat
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.retained_mode.events.artifact_events import (
    GetPreviewForArtifactRequest,
    PreviewGenerationPolicy,
)
from griptape_nodes.retained_mode.events.project_events import MacroPath
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.utils.async_utils import to_thread

from griptape_nodes_openexr.exr.channel_selection import (
    channels_in_layer,
    default_layer,
    list_layers,
    order_channels_for_display,
    select_alpha_channel,
    select_display_channels,
)
from griptape_nodes_openexr.exr.colour.color_controls import ImageColorControls
from griptape_nodes_openexr.exr.colour.ocio_helpers import (
    ColorParamsProtocol,
    read_color_settings,
)
from griptape_nodes_openexr.exr.colour.tone_mapping import EV_MAX, EV_MIN
from griptape_nodes_openexr.exr.display_window import (
    WindowFraming,
    add_window_mode_parameter,
    validate_window_mode,
    window_size,
)
from griptape_nodes_openexr.exr.exr_header_artifact import EXRChannelArtifact, EXRPartArtifact
from griptape_nodes_openexr.exr.header_metadata import header_metadata_parameters, header_metadata_values
from griptape_nodes_openexr.exr.header_protocol import HeaderRead
from griptape_nodes_openexr.exr.header_subprocess import read_header, read_header_async
from griptape_nodes_openexr.exr.rendering import render_part_png
from griptape_nodes_openexr.exr.sequence_helpers import resolve_sequence_path, sequence_path_parameter
from griptape_nodes_openexr.exr.viewer_launcher import handle_viewer_button_click
from griptape_nodes_openexr.reactive_parameters import (
    BackgroundBinding,
    Choice,
    ChoiceUpdate,
    IntegerSliderUpdate,
    ReactiveNode,
    ReactiveParameters,
)

if TYPE_CHECKING:
    from griptape_nodes.traits.button import Button, ButtonDetailsMessagePayload

    from griptape_nodes_openexr.exr.exr_types import EXRData, EXRPart

logger = logging.getLogger("griptape_nodes")

# The provider's friendly name, matched case-insensitively by the artifact manager.
_EXR_PROVIDER_NAME = "EXR"

# Slider bounds before a scan has told us the real sequence range. soft_limits=True
# means these only size the track, so a connection driving a frame outside them is
# still accepted.
_DEFAULT_FRAME_MIN = 0
_DEFAULT_FRAME_MAX = 100


class RenderKey(NamedTuple):
    """Everything that changes the rendered pixels.

    Named rather than a bare tuple so that adding a cache-affecting input is a type
    error at every construction site instead of a silently stale render.
    """

    scan_key: str
    source_stamp: tuple[int, int]
    frame_number: int
    part_index: int
    layer: str
    window_mode: str
    exposure_ev: float
    color_mode: str
    tone_mapping: str
    embed_color_profile: bool
    color_params: tuple | None


@dataclass(frozen=True)
class ScanState:
    """A completed header scan: the file it describes, and what it found.

    Frozen so a worker thread reads the whole scan as one snapshot rather than
    risking a tear across fields while the loop installs a newer one.
    """

    key: str
    sequence: Sequence
    header: HeaderRead
    source_stamp: tuple[int, int] | None

    @property
    def exr_data(self) -> EXRData:
        return self.header.data


@dataclass(frozen=True)
class _ScanSource:
    key: str
    sequence: Sequence
    source_stamp: tuple[int, int] | None

    def scanned(self, header: HeaderRead) -> ScanState:
        return ScanState(self.key, self.sequence, header, self.source_stamp)


class _Unchanged:
    """Sentinel: the cached scan still describes the path, so there is nothing to adopt.

    Distinct from None, which means the path resolved to nothing and whatever is
    cached belongs to a file the node is no longer pointing at.
    """


UNCHANGED = _Unchanged()


@dataclass(frozen=True)
class _FramePlan:
    """Everything resolved from the parameters before a frame can be rendered."""

    entry: SequenceEntry
    frame_note: str
    is_sequence: bool
    # The dropdown label ("1: diffuse"), which is what failure messages quote back.
    part_name: str
    part_index: int
    part: EXRPart
    exr_data: EXRData
    header_metadata: dict[str, str | float]
    layer: str
    window_mode: str
    exposure_ev: float
    color_mode: str
    tone_mapping: str
    embed_color_profile: bool
    color_params: ColorParamsProtocol | None

    @property
    def framing(self) -> WindowFraming:
        # From the frame being read, since each frame of a sequence carries its own windows.
        return WindowFraming.for_header(self.window_mode, self.part.header)


@dataclass(frozen=True)
class _HeaderSelection:
    scan: ScanState
    path: str
    part_index: int

    @property
    def key(self) -> tuple[int, str, int]:
        return id(self.scan), self.path, self.part_index

    def part_in(self, data: EXRData) -> EXRPart | None:
        if self.part_index >= len(data.parts):
            return None
        part = data.parts[self.part_index]
        # A missing part shifts later parts. Match the index and the original name.
        return part if part.header.name == self.scan.exr_data.parts[self.part_index].header.name else None


@dataclass(frozen=True)
class _InspectedHeader:
    selection: _HeaderSelection
    stamp: tuple[int, int] | None
    header: HeaderRead


@dataclass(frozen=True)
class RenderState:
    """A completed render: its cache key, the outputs it published, and its source file.

    The outputs are held alongside the key because the engine clears
    parameter_output_values whenever it marks the node unresolved, so a cache hit
    has to re-emit rather than assume the previous run's values survived.
    """

    key: RenderKey
    outputs: dict[str, Any]
    source_path: str


class ReadEXR(ReactiveNode):
    """Read an EXR file or frame sequence and emit a viewable image in one node.

    Takes a path or a Sequence, scans the header, decodes the selected part and
    layer, and emits a tone-mapped 8-bit PNG alongside the EXRPartArtifact and
    EXRChannelArtifact descriptors that carry the float data onward. Modelled on
    Nuke's Read node.

    Scalar outputs only: one frame per execution, with iteration left to the
    graph (wire `For Loop Start.index` into `frame`).

    The `openexr.header_only` setting is ignored here, since the node has to
    decode pixels for the selected part regardless of what the setting says.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)

        # Keyed on the resolved path, so a frame scrub reuses the scan.
        self._scan: ScanState | None = None
        self._render: RenderState | None = None
        self._inspected_header: _InspectedHeader | None = None
        self._settling_selectors = False

        self._path_param = sequence_path_parameter("path")
        self.add_parameter(self._path_param)

        self._selectors = PartSelectors.bind(self)
        self._live_scan = self.bind_background(
            self._path_param,
            work=self._scan_blocking,
            work_async=self._ascan_source,
            apply=self._apply_live_scan,
            key=_scan_key_for,
            snapshot=_snapshot_path,
            on_error=self._log_live_scan_failure,
        )

        self._frame_param = ParameterInt(
            name="frame",
            default_value=0,
            min_val=_DEFAULT_FRAME_MIN,
            max_val=_DEFAULT_FRAME_MAX,
            slider=True,
            # Mandatory, not cosmetic: the real range is unknown before the scan, and
            # without soft limits a connection pushing a frame outside the track raises
            # and aborts the run.
            soft_limits=True,
            tooltip=(
                "Absolute frame number to read, matching the filenames on disk. "
                "Connect For Loop Start.index to iterate. Hidden for a single file."
            ),
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            ui_options={"hide": True},
        )
        self.add_parameter(self._frame_param)

        self._window_mode_param = add_window_mode_parameter(self)

        # --- Color management ---
        color_group = ParameterGroup(name="Color Management", ui_options={"collapsed": True})
        with color_group:
            self._exposure_param = ParameterFloat(
                name="exposure",
                default_value=0.0,
                min_val=EV_MIN,
                max_val=EV_MAX,
                step=0.1,
                slider=True,
                tooltip="Exposure in EV stops applied before tone mapping or OCIO transform",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(color_group)
        self._color = ImageColorControls.bind(self, group=color_group)

        # --- Outputs ---
        self._image_param = Parameter(
            name="image",
            type="ImageUrlArtifact",
            output_type="ImageUrlArtifact",
            tooltip=(
                "8-bit PNG of the current frame, encoded with the selected display transform, "
                "for in-canvas display and downstream image nodes"
            ),
            allowed_modes={ParameterMode.OUTPUT},
            ui_options={"expander": True, "pulse_on_run": True},
        )
        self.add_parameter(self._image_param)

        self._part_param = Parameter(
            name="part",
            type="EXRPartArtifact",
            output_type="EXRPartArtifact",
            tooltip="Descriptor for the part that was read, carrying the float pixel data onward",
            allowed_modes={ParameterMode.OUTPUT},
            settable=False,
        )
        self.add_parameter(self._part_param)

        self._channels_param = Parameter(
            name="channels",
            type="list[EXRChannelArtifact]",
            output_type="list[EXRChannelArtifact]",
            tooltip="One descriptor per channel in the part that was read",
            allowed_modes={ParameterMode.OUTPUT},
            settable=False,
        )
        self.add_parameter(self._channels_param)

        self._output_file = ProjectFileParameter(
            node=self,
            name="output_file",
            default_filename="read_exr.png",
        )
        self._output_file.add_parameter()

        info_group = ParameterGroup(name="EXR Info", ui_options={"collapsed": True})
        with info_group:
            self._image_width_param = ParameterInt(
                name="image_width",
                display_name="Image Width",
                default_value=0,
                tooltip=(
                    "Width of the rendered image in pixels: the display window in 'display window' mode, "
                    "otherwise the data window"
                ),
                allowed_modes={ParameterMode.OUTPUT},
            )
            self._image_height_param = ParameterInt(
                name="image_height",
                display_name="Image Height",
                default_value=0,
                tooltip=(
                    "Height of the rendered image in pixels: the display window in 'display window' mode, "
                    "otherwise the data window"
                ),
                allowed_modes={ParameterMode.OUTPUT},
            )
            self._part_count_param = ParameterInt(
                name="part_count",
                display_name="Part Count",
                default_value=0,
                tooltip="Number of parts in the file",
                allowed_modes={ParameterMode.OUTPUT},
            )
            self._channel_count_param = ParameterInt(
                name="channel_count",
                display_name="Channel Count",
                default_value=0,
                tooltip="Number of channels in the part that was read",
                allowed_modes={ParameterMode.OUTPUT},
            )
            self._first_frame_param = ParameterInt(
                name="first_frame",
                display_name="First Frame",
                default_value=0,
                tooltip="Lowest frame number in the sequence; 0 for a single file",
                allowed_modes={ParameterMode.OUTPUT},
            )
            self._last_frame_param = ParameterInt(
                name="last_frame",
                display_name="Last Frame",
                default_value=0,
                tooltip="Highest frame number in the sequence; 0 for a single file",
                allowed_modes={ParameterMode.OUTPUT},
            )
            self._frame_count_param = ParameterInt(
                name="frame_count",
                display_name="Frame Count",
                default_value=0,
                tooltip="Number of frames in the sequence; 1 for a single file",
                allowed_modes={ParameterMode.OUTPUT},
            )
        self.add_node_element(info_group)
        metadata_group = ParameterGroup(name="Header Metadata", ui_options={"collapsed": True})
        self.add_node_element(metadata_group)
        for parameter in header_metadata_parameters():
            parameter.parent_element_name = metadata_group.name
            self.add_parameter(parameter)
        self._live_header = BackgroundBinding(
            self._header_selection_key,
            work=self._inspect_header,
            work_async=self._ainspect_header,
            apply=self._apply_inspected_header,
            key=lambda selection: selection.key,
            snapshot=None,
            on_error=self._log_header_inspection_failure,
        )
        self.observe_value_changes(self._path_param, self._invalidate_header_for_new_path)
        self.observe_value_changes(self._selectors.part_name, self._refresh_live_header)
        self.observe_value_changes(self._frame_param, self._refresh_live_header)
        # Cleared together on failure; see _on_fail.
        self._info_params = (
            self._image_width_param,
            self._image_height_param,
            self._part_count_param,
            self._channel_count_param,
            self._first_frame_param,
            self._last_frame_param,
            self._frame_count_param,
        )

        self._open_viewer_param = ParameterButton(
            name="open_in_viewer",
            label="Open in external viewer",
            tooltip="Open the source EXR file in the configured external viewer (or OS default)",
            on_click=self._on_open_viewer_click,
        )
        self.add_parameter(self._open_viewer_param)

        self._create_status_parameters(
            result_details_tooltip="Details about the EXR read result",
            result_details_placeholder="Read details will appear here.",
            parameter_group_initially_collapsed=True,
        )

    # ------------------------------------------------------------------
    # Value hooks
    # ------------------------------------------------------------------

    async def wait_for_pending_scan(self) -> None:
        """Wait for live scanning and preview; execution resolves the path independently."""
        await self._live_scan.wait()
        await self._live_header.wait()

    def _apply_live_scan(self, scanned: ScanState | _Unchanged | str | None) -> Callable[[], None] | None:
        accepted = self._adopt_scan_result(scanned)
        self._refresh_live_header()
        if accepted is None:
            return None
        # Capture the accepted source before dispatching the preview.
        return partial(self._request_canvas_preview, accepted.sequence.entries[0].path)

    def _log_live_scan_failure(self, raw_path: Any, error: Exception) -> None:
        logger.warning("ReadEXR '%s': failed to scan '%s'", self.name, raw_path, exc_info=error)
        self._clear_scan()
        self._refresh_live_header()

    def _adopt_scan_result(self, scanned: ScanState | _Unchanged | str | None) -> ScanState | None:
        """Adopt a fresh scan or clear caches when the current source did not resolve."""
        if isinstance(scanned, _Unchanged):
            return None
        if scanned is None or isinstance(scanned, str):
            self._clear_scan()
            return None
        self._adopt_scan(scanned)
        return scanned

    # ------------------------------------------------------------------
    # Scanning
    # ------------------------------------------------------------------

    def _clear_scan(self) -> None:
        self._scan = None
        self._render = None
        self._inspected_header = None

    def _resolve_scan_source(self, raw_path: Any) -> _ScanSource | _Unchanged | str | None:
        """Resolve a source and check the first frame's stamp before reading its header."""
        scan = self._scan
        key = _scan_key_for(raw_path)
        if not key:
            return None
        if scan is not None and key == scan.key:
            stamp = _file_stamp(scan.sequence.entries[0].path)
            if stamp is not None and stamp == scan.source_stamp:
                return UNCHANGED

        sequence = resolve_sequence_path(raw_path)
        if isinstance(sequence, str):
            return sequence

        # Stamp before reading so concurrent writes invalidate the cached header.
        return _ScanSource(key, sequence, _file_stamp(sequence.entries[0].path))

    def _scan_blocking(self, raw_path: Any) -> ScanState | _Unchanged | str | None:
        source = self._resolve_scan_source(raw_path)
        if not isinstance(source, _ScanSource):
            return source
        return source.scanned(read_header(source.sequence.entries[0].path))

    async def _ascan_source(self, raw_path: Any) -> ScanState | _Unchanged | str | None:
        source = await to_thread(self._resolve_scan_source, raw_path)
        if not isinstance(source, _ScanSource):
            return source
        return source.scanned(await read_header_async(source.sequence.entries[0].path))

    def _adopt_scan(self, scan: ScanState) -> None:
        """Install a completed scan and refresh the UI from it."""
        self._scan = scan
        self._inspected_header = None
        # Any cached render belongs to the file that just went away.
        self._render = None

        self._settling_selectors = True
        try:
            self._apply_scan_to_ui(scan.sequence, scan.exr_data)
        finally:
            self._settling_selectors = False

    async def _arefresh_scan(self, raw_path: Any) -> str | None:
        """Scan off the event loop, adopt the result and return any diagnostic."""
        key = _scan_key_for(raw_path)
        scanned = await self._ascan_source(raw_path)
        if key == _scan_key_for(self.get_parameter_value(self._path_param.name)):
            self._adopt_scan_result(scanned)
        return scanned if isinstance(scanned, str) else None

    def _apply_scan_to_ui(self, sequence: Sequence, exr_data: EXRData) -> None:
        """Populate the dropdowns and the frame slider range from a fresh scan."""
        part_choices = _part_choices_for(exr_data)
        part_changed = self._selectors.apply_choice_update(
            ChoiceUpdate(
                target="part_name",
                choices=tuple(part_choices),
                fallback=part_choices[0],
                visible=len(part_choices) > 1,
            )
        )
        if not part_changed:
            # A new header can change the layers while keeping the selected part name.
            self._selectors.refresh(self._selectors.part_name.name)

        is_sequence = len(sequence.entries) > 1
        IntegerSliderUpdate(
            minimum=sequence.first if is_sequence else _DEFAULT_FRAME_MIN,
            maximum=sequence.last if is_sequence else _DEFAULT_FRAME_MAX,
            visible=is_sequence,
            soft_limits=True,
        ).apply(self._frame_param)
        # ParameterInt uses 0 for an unset frame. See _select_entry.
        if is_sequence and not self.get_parameter_value(self._frame_param.name):
            self.set_parameter_value(self._frame_param.name, sequence.first, emit_change=False)

    def _invalidate_header_for_new_path(self) -> None:
        # An inline path scan may already have refreshed metadata for this path.
        if self._scan is None or self._scan.key != _scan_key_for(self.get_parameter_value(self._path_param.name)):
            self._refresh_live_header()

    def _header_selection(self) -> _HeaderSelection | None:
        scan = self._scan
        if scan is None or scan.key != _scan_key_for(self.get_parameter_value(self._path_param.name)):
            return None
        entry, _ = self._select_entry(scan.sequence, is_sequence=len(scan.sequence.entries) > 1)
        part_name = str(self.get_parameter_value(self._selectors.part_name.name) or "")
        index = _part_index_for(scan.exr_data, part_name)
        if entry is None or index is None:
            return None
        return _HeaderSelection(scan, entry.path, index)

    def _header_selection_key(self) -> tuple[int, str, int] | None:
        selection = self._header_selection()
        return selection.key if selection is not None else None

    def _refresh_live_header(self) -> None:
        if self._settling_selectors:
            return
        selection = self._header_selection()
        if selection is None or selection.path == selection.scan.sequence.entries[0].path:
            self._live_header.cancel()
            values = selection.scan.header.metadata[selection.part_index] if selection is not None else None
            self._publish_header_metadata(values)
        else:
            self._live_header.start(selection)

    @staticmethod
    def _inspect_header(selection: _HeaderSelection) -> _InspectedHeader:
        # Stamp before reading so an in-place rewrite invalidates the cached header.
        stamp = _file_stamp(selection.path)
        return _InspectedHeader(selection, stamp, read_header(selection.path))

    @staticmethod
    async def _ainspect_header(selection: _HeaderSelection) -> _InspectedHeader:
        stamp = await to_thread(_file_stamp, selection.path)
        return _InspectedHeader(selection, stamp, await read_header_async(selection.path))

    def _apply_inspected_header(self, result: _InspectedHeader) -> None:
        self._inspected_header = result
        selection = result.selection
        values = result.header.metadata[selection.part_index] if selection.part_in(result.header.data) else None
        self._publish_header_metadata(values)

    def _log_header_inspection_failure(self, selection: _HeaderSelection, error: Exception) -> None:
        logger.warning("ReadEXR '%s': failed to inspect '%s'", self.name, selection.path, exc_info=error)
        self._publish_header_metadata(None)

    def _publish_header_metadata(self, values: dict[str, str | float] | None) -> None:
        for name, value in (values if values is not None else header_metadata_values(None)).items():
            self.publish_update_to_parameter(name, value)

    def _layers_for_part(self, part_name: str) -> ChoiceUpdate | None:
        """Derive the layer control from the cached header for the selected part."""
        if self._scan is None:
            return None

        part = _part_for(self._scan.exr_data, part_name)
        channel_names = [channel.name for channel in part.channels]
        choices = list_layers(channel_names)
        return ChoiceUpdate(
            target="layer",
            choices=tuple(choices),
            fallback=default_layer(channel_names) or (choices[0] if choices else ""),
            visible=len(choices) > 1,
        )

    def _request_canvas_preview(self, source_path: str) -> None:
        """Request a provider preview for the source accepted by the live scan."""
        if self._param_has_incoming_connection(self._frame_param.name):
            return
        try:
            macro_path = MacroPath(ParsedMacro(source_path), {})
        except MacroSyntaxError:
            logger.debug("ReadEXR '%s': path is not a usable macro, skipping preview", self.name)
            return

        result = GriptapeNodes.handle_request(
            GetPreviewForArtifactRequest(
                macro_path=macro_path,
                artifact_provider_name=_EXR_PROVIDER_NAME,
                preview_generation_policy=PreviewGenerationPolicy.ONLY_IF_STALE,
            )
        )
        if result.failed():
            logger.debug("ReadEXR '%s': no canvas preview available - %s", self.name, result.result_details)

    # ------------------------------------------------------------------
    # Introspection used by the dropdowns (and by tests)
    # ------------------------------------------------------------------

    def _part_choices(self) -> list[str]:
        if self._scan is None:
            return []
        return _part_choices_for(self._scan.exr_data)

    def _layer_choices(self) -> list[str]:
        if self._scan is None:
            return []
        part = _part_for(self._scan.exr_data, self.get_parameter_value(self._selectors.part_name.name))
        return list_layers([channel.name for channel in part.channels])

    # ------------------------------------------------------------------
    # Buttons and failure
    # ------------------------------------------------------------------

    def _on_open_viewer_click(
        self,
        button: Button,  # noqa: ARG002
        button_details: ButtonDetailsMessagePayload,  # noqa: ARG002
    ) -> NodeMessageResult | None:
        render = self._render
        return handle_viewer_button_click(self.name, render.source_path if render is not None else None)

    def _on_fail(self, details: str) -> None:
        self._render = None
        self.parameter_output_values[self._image_param.name] = None
        self.parameter_output_values[self._part_param.name] = None
        self.parameter_output_values[self._channels_param.name] = None
        # The info outputs go too. Leaving them behind publishes a mixed state where the
        # dimensions describe the last good read and the bounds describe the failed one,
        # which is worse than publishing nothing.
        for parameter in self._info_params:
            self.parameter_output_values[parameter.name] = 0
        self._live_header.cancel()
        self._publish_header_metadata(None)
        self._set_status_results(was_successful=False, result_details=details)

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def aprocess(self) -> None:
        """Resolve the parameters to one frame, render it, and publish the outputs.

        Each step below returns `None` when it has already called `_on_fail`, so the
        spine stays a flat sequence of guards.
        """
        self._clear_execution_status()

        try:
            color_mode, tone_mapping, color_params = read_color_settings(
                self, self._color.color_mode, self._color.tone_mapping, self._color.color_params
            )
        except ValueError as e:
            self._on_fail(str(e))
            return

        scan = await self._aresolve_scan()
        if scan is None:
            return

        is_sequence = self._publish_sequence_info(scan)

        plan = self._plan_frame(
            scan, is_sequence=is_sequence, color_mode=color_mode, tone_mapping=tone_mapping, color_params=color_params
        )
        if plan is None:
            return

        render_key = self._render_key_for(scan, plan)
        if render_key is None:
            return

        cached = self._render
        if cached is not None and render_key == cached.key:
            self._emit_render(cached.outputs)
            details = f"Reused cached render of {_part_label(plan.part, plan.part_index)}{plan.frame_note}"
            self._set_status_results(was_successful=True, result_details=details)
            return

        plan = await self._aread_frame_header(scan, plan, render_key.source_stamp)
        if plan is None:
            return

        channels = self._select_channels(plan)
        if channels is None:
            return
        selected, alpha_channel = channels

        rendered = await self._arender_png(plan, selected, alpha_channel)
        if rendered is None:
            return
        png_bytes, tone_mode = rendered

        artifact = self._write_png(png_bytes, plan)
        if artifact is None:
            return

        outputs = self._build_outputs(plan, artifact)
        self._emit_render(outputs)
        self._render = RenderState(key=render_key, outputs=outputs, source_path=plan.entry.path)

        alpha_info = f", alpha: {alpha_channel}" if alpha_channel else ""
        details = (
            f"Read {_part_label(plan.part, plan.part_index)}{plan.frame_note} - "
            f"{outputs[self._image_width_param.name]}x{outputs[self._image_height_param.name]} ({plan.window_mode}), "
            f"channels: {selected}{alpha_info}, EV={plan.exposure_ev:+.1f}, {tone_mode}"
        )
        self._set_status_results(was_successful=True, result_details=details)
        logger.info("ReadEXR '%s': %s", self.name, details)

    async def _aresolve_scan(self) -> ScanState | None:
        """Refresh the scan for the current path. Returns None after calling `_on_fail`."""
        raw_path = self.get_parameter_value(self._path_param.name)
        if not _scan_key_for(raw_path):
            self._on_fail("No path provided")
            return None

        # LoadEXR hard-fails on a cache miss here. Scanning instead is what makes the
        # node work cold after a workflow reload, and in a worker that never saw the
        # after_value_set hook.
        try:
            diagnostic = await self._arefresh_scan(raw_path)
        except (ValueError, RuntimeError) as e:
            self._on_fail(f"Failed to scan EXR header: {e}")
            return None

        if diagnostic is not None:
            self._on_fail(diagnostic)
            return None
        scan = self._scan
        if scan is None:
            self._on_fail(f"No EXR found at '{_describe_path(raw_path)}'")
            return None
        return scan

    def _publish_sequence_info(self, scan: ScanState) -> bool:
        """Publish the sequence bounds and return whether this is a sequence at all."""
        sequence = scan.sequence
        is_sequence = len(sequence.entries) > 1
        self.parameter_output_values[self._first_frame_param.name] = sequence.first if is_sequence else 0
        self.parameter_output_values[self._last_frame_param.name] = sequence.last if is_sequence else 0
        self.parameter_output_values[self._frame_count_param.name] = len(sequence.entries)
        return is_sequence

    def _plan_frame(
        self,
        scan: ScanState,
        *,
        is_sequence: bool,
        color_mode: str,
        tone_mapping: str,
        color_params: ColorParamsProtocol | None,
    ) -> _FramePlan | None:
        """Resolve frame, part and colour settings. Returns None after calling `_on_fail`."""
        try:
            window_mode = validate_window_mode(str(self.get_parameter_value(self._window_mode_param.name)))
        except ValueError as e:
            self._on_fail(str(e))
            return None
        exr_data = scan.exr_data

        entry, frame_note = self._select_entry(scan.sequence, is_sequence=is_sequence)
        if entry is None:
            self._on_fail(frame_note)
            return None

        part_name = str(self.get_parameter_value(self._selectors.part_name.name) or "")
        part_index = _part_index_for(exr_data, part_name)
        if part_index is None:
            self._on_fail(f"Part '{part_name}' is not in this file")
            return None

        return _FramePlan(
            entry=entry,
            frame_note=frame_note,
            is_sequence=is_sequence,
            part_name=part_name,
            part_index=part_index,
            part=exr_data.parts[part_index],
            exr_data=exr_data,
            header_metadata=scan.header.metadata[part_index],
            layer=str(self.get_parameter_value(self._selectors.layer.name) or ""),
            window_mode=window_mode,
            exposure_ev=float(self.get_parameter_value(self._exposure_param.name) or 0.0),
            color_mode=color_mode,
            tone_mapping=tone_mapping,
            embed_color_profile=bool(self.get_parameter_value(self._color.embed_color_profile.name)),
            color_params=color_params,
        )

    def _render_key_for(self, scan: ScanState, plan: _FramePlan) -> RenderKey | None:
        """Build the render cache key. Returns None after calling `_on_fail`."""
        # The frame actually being read, not frame 1: one stat against a multi-second
        # decode. A frame that vanished between the scan and now fails here rather than
        # as an OpenEXR exception from inside the worker thread.
        source_stamp = _file_stamp(plan.entry.path)
        if source_stamp is None:
            self._on_fail(f"Cannot read{plan.frame_note}: '{plan.entry.path}' is missing or unreadable")
            return None

        return RenderKey(
            scan_key=scan.key,
            source_stamp=source_stamp,
            frame_number=plan.entry.number,
            part_index=plan.part_index,
            layer=plan.layer,
            window_mode=plan.window_mode,
            exposure_ev=plan.exposure_ev,
            color_mode=plan.color_mode,
            tone_mapping=plan.tone_mapping,
            embed_color_profile=plan.embed_color_profile,
            # The artifact's values, not its identity: an upstream OCIO node can mutate
            # and re-emit the same object, which leaves id() unchanged and would serve a
            # stale image for the new display.
            color_params=_color_params_key(plan.color_params),
        )

    async def _aread_frame_header(self, scan: ScanState, plan: _FramePlan, stamp: tuple[int, int]) -> _FramePlan | None:
        """Read the actual frame, reusing a live inspection of the same file version."""
        if plan.entry.path == scan.sequence.entries[0].path:
            return plan

        selection = _HeaderSelection(scan, plan.entry.path, plan.part_index)
        cached = self._inspected_header
        if cached is not None and cached.selection.key == selection.key and cached.stamp == stamp:
            header = cached.header
        else:
            try:
                header = await read_header_async(selection.path)
            except (ValueError, RuntimeError) as e:
                self._on_fail(f"Failed to read the header of{plan.frame_note}: {e}")
                return None

        part = selection.part_in(header.data)
        if part is None:
            self._on_fail(f"Part '{plan.part_name}' is not in{plan.frame_note}")
            return None
        return replace(plan, exr_data=header.data, part=part, header_metadata=header.metadata[plan.part_index])

    def _select_channels(self, plan: _FramePlan) -> tuple[list[str], str | None] | None:
        """Pick the channels to display. Returns None after calling `_on_fail`."""
        channel_names = [channel.name for channel in plan.part.channels]
        candidates = channels_in_layer(channel_names, plan.layer) if plan.layer else channel_names
        if not candidates:
            # The layer dropdown is built from frame 1, so a later frame can lack it.
            self._on_fail(f"Layer '{plan.layer}' is not in {_part_label(plan.part, plan.part_index)}{plan.frame_note}")
            return None

        selected = select_display_channels(candidates)
        if selected is None:
            self._on_fail(f"No channels found in {_part_label(plan.part, plan.part_index)}")
            return None

        return selected, select_alpha_channel(candidates, selected)

    async def _arender_png(
        self, plan: _FramePlan, selected: list[str], alpha_channel: str | None
    ) -> tuple[bytes, str] | None:
        """Decode and encode the frame off the loop. Returns None after calling `_on_fail`.

        On a 4K frame this is ~3.2s of CPU, which would otherwise freeze the canvas for
        the whole run.
        """
        try:
            return await to_thread(
                self._render_png,
                plan.entry.path,
                plan.part_index,
                selected,
                alpha_channel,
                plan.exposure_ev,
                plan.color_params,
                plan.tone_mapping,
                plan.embed_color_profile,
                plan.framing,
            )
        except (ValueError, RuntimeError) as e:
            self._on_fail(str(e))
            return None

    def _write_png(self, png_bytes: bytes, plan: _FramePlan) -> ImageUrlArtifact | None:
        """Save the PNG into the project. Returns None after calling `_on_fail`."""
        try:
            # The frame number goes into the filename so a loop leaves a clean numbered
            # set; a single file keeps the plain name.
            extra_vars: dict[str, str | int] = {"_index": plan.entry.number} if plan.is_sequence else {}
            destination = self._output_file.build_file(**extra_vars)
            saved = destination.write_bytes(png_bytes)
        except Exception as e:  # noqa: BLE001 - surfaced as a node failure
            self._on_fail(f"Failed to save image: {e}")
            return None
        return ImageUrlArtifact(saved.location)

    def _build_outputs(self, plan: _FramePlan, artifact: ImageUrlArtifact) -> dict[str, Any]:
        """Assemble the published outputs for a completed render."""
        part = plan.part
        width, height = window_size(plan.framing)
        part_artifact = EXRPartArtifact(
            file_path=plan.entry.path,
            part_index=plan.part_index,
            name=part.header.name,
            width=part.width,
            height=part.height,
            header=part.header,
            channels=part.channels,
            frame_number=plan.entry.number if plan.is_sequence else None,
        )
        channel_artifacts = [
            EXRChannelArtifact(file_path=plan.entry.path, part_index=plan.part_index, channel=channel)
            # R, G, B, A rather than the alphabetical order EXR stores, matching LoadEXR.
            for channel in order_channels_for_display(part.channels)
        ]

        return {
            self._image_param.name: artifact,
            self._part_param.name: part_artifact,
            self._channels_param.name: channel_artifacts,
            self._image_width_param.name: width,
            self._image_height_param.name: height,
            self._part_count_param.name: len(plan.exr_data.parts),
            self._channel_count_param.name: len(part.channels),
            **plan.header_metadata,
        }

    def _render_png(  # noqa: PLR0913, PLR0917
        self,
        file_path: str,
        part_index: int,
        selected: list[str],
        alpha_channel: str | None,
        ev: float,
        color_params: ColorParamsProtocol | None,
        tone_mapping: str,
        embed_color_profile: bool,
        framing: WindowFraming,
    ) -> tuple[bytes, str]:
        """Decode the selected channels and encode them as PNG bytes.

        Synchronous and CPU-bound; callers run it through `to_thread`. OCIO dispatch
        happens in here too, which is already how EXRSequenceToPreview calls it (per
        frame, on a thread pool), so the request path is known to work off the loop.
        """
        return render_part_png(
            file_path=file_path,
            part_index=part_index,
            selected=selected,
            alpha_channel=alpha_channel,
            ev=ev,
            color_params=color_params,
            tone_mapping=tone_mapping,
            embed_color_profile=embed_color_profile,
            framing=framing,
        )

    def _emit_render(self, outputs: dict[str, Any]) -> None:
        """Publish a render's outputs, whether it was just computed or came from the cache."""
        self._live_header.cancel()
        for name, value in outputs.items():
            self.parameter_output_values[name] = value
        self.publish_update_to_parameter(self._image_param.name, outputs[self._image_param.name])

    def _select_entry(self, sequence: Sequence, *, is_sequence: bool) -> tuple[SequenceEntry | None, str]:
        """Pick the entry for the requested frame.

        Returns the entry plus a note for the status details, or `(None, reason)`
        when the requested frame is absent from the sequence.
        """
        if not is_sequence:
            return sequence.entries[0], ""

        requested = self.get_parameter_value(self._frame_param.name)
        # ParameterInt's converter maps None and "" to 0 and the parameter defaults to 0,
        # so unset and an explicit frame 0 arrive here as the same int. They also pick the
        # same entry either way: the engine's scanner drops negative frame numbers, so
        # sequence.first is never below 0 and the clamp below would land on entries[0].
        if not requested:
            return sequence.entries[0], f" frame {sequence.entries[0].number}"

        try:
            requested = int(requested)
        except (TypeError, ValueError):
            # Unreachable through a connection or a property set: ParameterInt's converter
            # runs first and raises there. This catches a direct parameter_values write,
            # so it fails the node rather than letting the exception escape aprocess and
            # leave the previous run's outputs published.
            return None, f"Frame value {requested!r} is not a number"

        clamped = max(sequence.first, min(sequence.last, requested))
        for entry in sequence.entries:
            if entry.number == clamped:
                note = f" frame {clamped}"
                if clamped != requested:
                    note += f" (clamped from {requested}, sequence is {sequence.first}-{sequence.last})"
                return entry, note

        # The scan already applied the user's MissingItemPolicy, so a gap here is their
        # decision to tolerate. Re-deciding it would override them.
        reason = (
            f"Frame {clamped} is not in the sequence (it spans {sequence.first}-{sequence.last} "
            f"with {len(sequence.entries)} frame(s) present). Rescan with a SKIP or FILL_NEAREST "
            f"missing-item policy to tolerate gaps."
        )
        return None, reason


class PartSelectors(ReactiveParameters):
    """Part and layer controls populated from the source header."""

    # Accept saved selections before the header arrives and supplies the choices.
    part_name = Choice(
        choices=(),
        default="",
        tooltip="Which part of the file to read. Hidden for single-part files.",
        allow_custom=True,
        initially_hidden=True,
        on_value_changed=ReadEXR._layers_for_part,
    )
    layer = Choice(
        choices=(),
        default="",
        tooltip="Which layer of the selected part to render. Hidden when the part has one layer.",
        allow_custom=True,
        initially_hidden=True,
    )


# ---------------------------------------------------------------------------
# Module helpers
# ---------------------------------------------------------------------------


def _color_params_key(color_params: ColorParamsProtocol | None) -> tuple | None:
    """The parts of an OCIO artifact that change the rendered pixels."""
    if color_params is None:
        return None
    return (
        getattr(color_params, "source_colorspace", None),
        getattr(color_params, "display", None),
        getattr(color_params, "view", None),
        getattr(color_params, "config_path", None),
    )


def _snapshot_path(raw_path: Any) -> Any:
    """Capture connected sequences for a worker before the graph can change them."""
    if isinstance(raw_path, Sequence):
        return raw_path.model_copy(deep=True)
    if isinstance(raw_path, dict):
        return deepcopy(raw_path)
    return raw_path


def _file_stamp(path: str) -> tuple[int, int] | None:
    """(mtime_ns, size) for a frame, or None when it cannot be stat'd.

    Deliberately not folded into `_scan_key_for`: that stays a pure, non-raising key
    function, and it runs on the event loop for every superseded-scan check.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _sequence_scan_key(directory: str, pattern: str, entries: list[Any]) -> str:
    """A cache key covering everything that identifies a connected Sequence's content.

    The pattern alone (e.g. "render.####.exr") is shared by every version of a shot,
    so a re-scan that picks up newly rendered frames, or a switch from one render
    directory to another with the same filenames, must still produce a different key.
    """
    numbers = ",".join(str(e.number if isinstance(e, SequenceEntry) else e.get("number")) for e in entries)
    return f"{directory}|{pattern}|{numbers}"


def _scan_key_for(raw_path: Any) -> str:
    """A stable cache key for a path parameter value, empty when there is nothing to read."""
    if raw_path is None:
        return ""
    if isinstance(raw_path, Sequence):
        if not raw_path.pattern:
            return raw_path.entries[0].path if raw_path.entries else ""
        return _sequence_scan_key(raw_path.directory, raw_path.pattern, raw_path.entries)
    if isinstance(raw_path, dict):
        entries = raw_path.get("entries") or []
        pattern = raw_path.get("pattern")
        if not pattern:
            return str(entries[0].get("path", "")) if entries else ""
        return _sequence_scan_key(str(raw_path.get("directory") or ""), str(pattern), entries)
    return str(raw_path).strip()


def _describe_path(raw_path: Any) -> str:
    return _scan_key_for(raw_path) or "<empty>"


def _part_choices_for(exr_data: EXRData) -> list[str]:
    """Dropdown labels for a file's parts, index-prefixed so unnamed parts stay distinct."""
    return [f"{index}: {part.header.name or part.name or 'part'}" for index, part in enumerate(exr_data.parts)]


def _part_index_for(exr_data: EXRData, choice: str) -> int | None:
    if not choice:
        return 0
    index_text, _, _ = choice.partition(":")
    try:
        index = int(index_text)
    except ValueError:
        return None
    return index if 0 <= index < len(exr_data.parts) else None


def _part_for(exr_data: EXRData, choice: str) -> EXRPart:
    index = _part_index_for(exr_data, choice)
    return exr_data.parts[index if index is not None else 0]


def _part_label(part: EXRPart, part_index: int) -> str:
    name = part.header.name or part.name
    return f"'{name}'" if name else f"part {part_index}"
