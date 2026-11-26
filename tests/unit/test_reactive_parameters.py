"""Exercise reactive declarations through the engine's real parameter setter."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest
from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup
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


@pytest.mark.asyncio
async def test_async_work_runs_on_the_loop_and_supersession_cancels_it() -> None:
    node = ReactiveNode("example")
    parameter = Parameter(name="path")
    node.add_parameter(parameter)
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()
    applied: list[str] = []

    def run_inline(value: str) -> str:
        pytest.fail(f"Inline work ran for {value}")

    async def work(value: str) -> str:
        assert threading.get_ident() == loop_thread
        if value == "old":
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        await release.wait()
        return value

    binding = node.bind_background(parameter, work=run_inline, work_async=work, apply=applied.append, key=str)
    node.set_parameter_value("path", "old")
    await asyncio.wait_for(started.wait(), timeout=5)
    waiter = asyncio.create_task(binding.wait())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not cancelled.is_set()

    node.set_parameter_value("path", "new")
    release.set()
    await asyncio.wait_for(binding.wait(), timeout=5)
    await asyncio.wait_for(cancelled.wait(), timeout=5)

    assert applied == ["new"]


def test_background_binding_runs_inline_for_live_sets_without_a_loop() -> None:
    node = ReactiveNode("example")
    parameter = Parameter(name="path")
    node.add_parameter(parameter)
    applied: list[tuple[object, int]] = []
    bind_thread = threading.get_ident()

    def apply(value: object) -> None:
        applied.append((value, threading.get_ident()))

    async def work_async(value: object) -> object:
        pytest.fail(f"Async work ran for {value}")

    node.bind_background(parameter, work=lambda value: value, work_async=work_async, apply=apply, key=str)
    node.set_parameter_value("path", "saved", initial_setup=True)
    assert applied == []

    node.set_parameter_value("path", "edited")

    assert applied == [("edited", bind_thread)]


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True], ids=["cancel-waiter", "supersede-job"])
async def test_background_waiters_keep_the_latest_job_tracked(replace: bool) -> None:
    loop = asyncio.get_running_loop()
    node = ReactiveNode("example")
    parameter = Parameter(name="path")
    node.add_parameter(parameter)
    started = {name: asyncio.Event() for name in ("old", "new")}
    release = {name: threading.Event() for name in started}
    applied: list[tuple[str, int]] = []

    def work(value: str) -> str:
        loop.call_soon_threadsafe(started[value].set)
        if not release[value].wait(timeout=5):
            raise RuntimeError(f"Test did not release {value}")
        return value

    def apply(value: str) -> None:
        applied.append((value, threading.get_ident()))

    binding = node.bind_background(parameter, work=work, apply=apply, key=str)
    node.set_parameter_value("path", "old")
    waiting = asyncio.Event()

    async def wait_for_job() -> None:
        waiting.set()
        await binding.wait()

    waiter = asyncio.create_task(wait_for_job())
    try:
        await asyncio.wait_for(started["old"].wait(), timeout=5)
        await waiting.wait()
        if replace:
            node.set_parameter_value("path", "new")
            await asyncio.wait_for(started["new"].wait(), timeout=5)
            release["old"].set()
        else:
            waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        latest_waiting = asyncio.Event()

        async def wait_for_latest() -> None:
            latest_waiting.set()
            await binding.wait()

        latest_waiter = asyncio.create_task(wait_for_latest())
        await latest_waiting.wait()
        assert not latest_waiter.done()
        assert applied == []
        latest_name = "new" if replace else "old"
        release[latest_name].set()
        await asyncio.wait_for(latest_waiter, timeout=5)
        assert applied == [(latest_name, threading.get_ident())]
    finally:
        for gate in release.values():
            gate.set()
        try:
            await waiter
        except asyncio.CancelledError:
            if not waiter.cancelled():
                raise
        await binding.wait()


@pytest.mark.asyncio
async def test_background_rechecks_a_mutable_parameter_key_after_dispatch() -> None:
    loop = asyncio.get_running_loop()
    node = ReactiveNode("example")
    parameter = Parameter(name="source")
    node.add_parameter(parameter)
    started = asyncio.Event()
    release = threading.Event()
    seen: list[str] = []
    applied: list[str] = []

    def work(value: dict[str, Any]) -> str:
        loop.call_soon_threadsafe(started.set)
        if not release.wait(timeout=5):
            raise RuntimeError("Test did not release the worker")
        name = str(value["name"])
        seen.append(name)
        return name

    binding = node.bind_background(
        parameter, work=work, apply=applied.append, key=lambda value: value["name"], snapshot=dict
    )
    source = {"name": "before"}
    node.set_parameter_value("source", source)
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        source["name"] = "after"
    finally:
        release.set()
        await binding.wait()

    assert seen == ["before"]
    assert applied == []
