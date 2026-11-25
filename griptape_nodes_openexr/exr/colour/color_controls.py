"""Shared declarations for the OpenEXR nodes' reactive colour controls."""

from griptape_nodes_openexr.exr.colour.ocio_helpers import COLOR_MODE_BASIC, COLOR_MODE_OCIO
from griptape_nodes_openexr.exr.colour.tone_mapping import (
    TONE_CHOICES,
    TONE_CURVES_DESCRIPTION,
    TONE_DEFAULT,
    normalise_tone_mapping_parameter,
)
from griptape_nodes_openexr.reactive_parameters import ArtifactInput, Choice, ReactiveParameters, Toggle, When


class ColorControls(ReactiveParameters):
    """Colour controls shared by the image and video nodes."""

    color_mode = Choice(
        choices=(COLOR_MODE_BASIC, COLOR_MODE_OCIO),
        default=COLOR_MODE_BASIC,
        persist="_color_mode",
        tooltip="'basic' uses local tone mapping; 'ocio' uses the connected OCIOColorParamsArtifact.",
    )
    tone_mapping = Choice(
        choices=tuple(TONE_CHOICES),
        default=TONE_DEFAULT,
        tooltip=f"Display transform when color_mode is 'basic'. {TONE_CURVES_DESCRIPTION}",
        visible_when=When("color_mode", not_equals=COLOR_MODE_OCIO),
        converter=normalise_tone_mapping_parameter,
        # Preserve retired saved values so execution can report them.
        allow_custom=True,
    )
    color_params = ArtifactInput(
        "OCIOColorParamsArtifact",
        tooltip="OCIO color parameters (source colorspace, display, view). Required when color_mode is 'ocio'.",
        visible_when=When("color_mode", equals=COLOR_MODE_OCIO),
    )


class ImageColorControls(ColorControls):
    """Add ICC profile embedding for still image output."""

    embed_color_profile = Toggle(
        default=False,
        tooltip=(
            "Embed an ICC profile describing the selected display transform. Off: the image is "
            "untagged and the viewer uses its default colour interpretation. If that default is sRGB, "
            "'Linear sRGB to rec709' and 'Linear sRGB to rec1886' look different from 'Linear sRGB to sRGB'. "
            "On: the file is labelled for "
            "other applications, and transforms sharing the same source primaries then look "
            "the same in a colour-managed viewer."
        ),
        visible_when=When("color_mode", not_equals=COLOR_MODE_OCIO),
    )
