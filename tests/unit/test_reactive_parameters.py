"""Exercise reactive declarations through the engine's real parameter setter."""

from __future__ import annotations

import pytest
from griptape_nodes.exe_types.core_types import ParameterGroup
from griptape_nodes.traits.options import Options

from griptape_nodes_openexr.reactive_parameters import (
    ArtifactInput,
    Choice,
    ChoiceUpdate,
    ReactiveNode,
    ReactiveParameters,
    Toggle,
    When,
)


class Controls(ReactiveParameters):
    mode = Choice(choices=("basic", "advanced"), default="basic", persist=True)
    custom = Choice(choices=("one",), default="one", visible_when=When("mode", not_equals="advanced"))
    source = ArtifactInput("ExampleArtifact", visible_when=When("mode", equals="advanced"))


class ImageControls(Controls):
    enabled = Toggle(default=False, persist="_legacy_enabled")


def test_bind_registers_inherited_fields_in_order() -> None:
    node = ReactiveNode("example")
    group = ParameterGroup(name="Controls")
    node.add_node_element(group)

    controls = ImageControls.bind(node, group=group)

    assert group.children == [controls.mode, controls.custom, controls.source, controls.enabled]
    assert controls.mode is node.get_parameter_by_name("mode")
    assert controls.enabled.default_value is False
    assert controls.source.input_types == ["ExampleArtifact"]


def test_bind_rejects_unattached_group_before_registration() -> None:
    node = ReactiveNode("example")
    group = ParameterGroup(name="Controls")

    with pytest.raises(ValueError, match="Attach group 'Controls'"):
        Controls.bind(node, group=group)

    assert node.get_parameter_by_name("mode") is None


def test_unknown_condition_field_is_rejected_before_registration() -> None:
    class BrokenControls(ReactiveParameters):
        valid = Toggle(default=False)
        broken = Toggle(default=False, visible_when=When("missing", equals=True))

    node = ReactiveNode("example")

    with pytest.raises(ValueError, match="missing"):
        BrokenControls.bind(node)

    assert node.get_parameter_by_name("valid") is None


def test_bound_nodes_have_independent_visibility_and_traits() -> None:
    first = ReactiveNode("first")
    second = ReactiveNode("second")
    first_controls = Controls.bind(first)
    second_controls = Controls.bind(second)
    first_options = next(iter(first_controls.mode.find_elements_by_type(Options)))
    second_options = next(iter(second_controls.mode.find_elements_by_type(Options)))

    first.set_parameter_value("mode", "advanced")
    first_options.choices.append("extra")

    assert first_controls.mode is not second_controls.mode
    assert second_options.choices == ["basic", "advanced"]
    assert first_controls.source.ui_options["hide"] is False
    assert second_controls.source.ui_options["hide"] is True
    assert "_parameter_updates.mode" not in second.metadata


def test_persistence_uses_generated_and_explicit_keys() -> None:
    node = ReactiveNode("example", metadata={"_parameter_updates.mode": "advanced", "_legacy_enabled": True})
    controls = ImageControls.bind(node)

    assert controls.source.ui_options["hide"] is False
    assert node.get_parameter_value("mode") == "basic"
    assert node.get_parameter_value("enabled") is False
    assert node.metadata["_legacy_enabled"] is True

    node.set_parameter_value("mode", "basic")
    node.set_parameter_value("enabled", False)
    node.set_parameter_value("custom", "one")

    assert node.metadata["_parameter_updates.mode"] == "basic"
    assert node.metadata["_legacy_enabled"] is False
    assert "_parameter_updates.enabled" not in node.metadata
    assert "_parameter_updates.custom" not in node.metadata
    assert controls.source.ui_options["hide"] is True
    assert controls.custom.ui_options["hide"] is False


def test_visibility_without_persistence_ignores_metadata() -> None:
    class TransientControls(ReactiveParameters):
        enabled = Toggle(default=False, persist=False)
        source = ArtifactInput("ExampleArtifact", visible_when=When("enabled", equals=True))

    node = ReactiveNode("example", metadata={"_parameter_updates.enabled": True})
    controls = TransientControls.bind(node)

    assert controls.source.ui_options["hide"] is True

    node.set_parameter_value("enabled", True)

    assert controls.source.ui_options["hide"] is False

    node.set_parameter_value("enabled", False)

    assert controls.source.ui_options["hide"] is True
    assert node.metadata["_parameter_updates.enabled"] is True


def test_restored_choice_uses_converted_value_without_writing_metadata() -> None:
    node = ReactiveNode("example", metadata={"_parameter_updates.mode": "advanced"})
    controls = Controls.bind(node)

    node.set_parameter_value("mode", "retired", initial_setup=True)

    assert node.get_parameter_value("mode") == "basic"
    assert controls.source.ui_options["hide"] is True
    assert node.metadata["_parameter_updates.mode"] == "advanced"


class _DropdownNode(ReactiveNode):
    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.calls: list[str] = []
        self.update: ChoiceUpdate | None = None


def _dependent_choices(node: _DropdownNode, value: str) -> ChoiceUpdate | None:
    node.calls.append(value)
    return node.update


class DependentControls(ReactiveParameters):
    source = Choice(choices=("first", "second"), default="first", on_value_changed=_dependent_choices)
    target = Choice(choices=(), default="", allow_custom=True, initially_hidden=True)
    toggle = Toggle(default=False)


def test_handler_runs_after_live_set_and_on_explicit_refresh() -> None:
    node = _DropdownNode("example")
    controls = DependentControls.bind(node)
    node.update = ChoiceUpdate(target="target", choices=("one", "two"), fallback="two", visible=True)

    assert node.calls == []
    node.set_parameter_value("source", "second", initial_setup=True)
    assert node.calls == []

    controls.refresh("source")

    assert node.calls == ["second"]
    assert controls.target.ui_options["simple_dropdown"] == ["one", "two"]
    assert controls.target.ui_options["hide"] is False
    assert node.get_parameter_value("target") == "two"

    node.set_parameter_value("source", "retired", emit_change=False)

    assert node.calls == ["second", "first"]


def test_none_from_handler_leaves_dropdown_unchanged() -> None:
    node = _DropdownNode("example")
    controls = DependentControls.bind(node)
    node.set_parameter_value("target", "saved", initial_setup=True)

    node.set_parameter_value("source", "second")

    assert node.calls == ["second"]
    assert node.get_parameter_value("target") == "saved"
    assert controls.target.ui_options["simple_dropdown"] == []
    assert controls.target.ui_options["hide"] is True


def test_choices_are_tracked_when_value_and_visibility_are_unchanged() -> None:
    node = _DropdownNode("example")
    controls = DependentControls.bind(node)
    node.update = ChoiceUpdate(target="target", choices=("keep", "old"), fallback="old", visible=True)
    node.set_parameter_value("target", "keep", initial_setup=True)
    controls.refresh("source")
    node.emit_parameter_changes()

    node.update = ChoiceUpdate(target="target", choices=("keep", "new"), fallback="new", visible=True)
    node.set_parameter_value("source", "second")

    assert node.get_parameter_value("target") == "keep"
    assert controls.target.ui_options["hide"] is False
    assert controls.target.get_changes()["ui_options"]["simple_dropdown"] == ["keep", "new"]


@pytest.mark.parametrize("target", ["missing", "toggle", "outside"])
def test_update_requires_a_dropdown_in_the_bound_group(target: str) -> None:
    class OtherControls(ReactiveParameters):
        outside = Choice(choices=("original",), default="original")

    node = _DropdownNode("example")
    other = OtherControls.bind(node)
    controls = DependentControls.bind(node)
    node.update = ChoiceUpdate(target=target, choices=("new",), fallback="new", visible=True)

    with pytest.raises(ValueError, match=target):
        controls.refresh("source")

    assert other.outside.ui_options["simple_dropdown"] == ["original"]
    assert node.get_parameter_value("toggle") is False
