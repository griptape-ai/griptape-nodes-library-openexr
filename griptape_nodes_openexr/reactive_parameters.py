"""Declare and bind small groups of reactive Griptape parameters."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Self, cast, overload

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

logger = logging.getLogger("griptape_nodes")


def _set_visibility(parameter: Parameter, *, visible: bool, options_changed: bool = False) -> None:
    hidden = not visible
    if parameter.ui_options.get("hide") is not hidden:
        parameter.update_ui_options({"hide": hidden})
    elif options_changed:
        parameter.report_ui_options_change()


@dataclass(frozen=True)
class When:
    """Show a control based on the value of another field in its schema."""

    source: str
    equals: str | bool | None = field(default=None, kw_only=True)
    not_equals: str | bool | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        if (self.equals is None) == (self.not_equals is None):
            msg = "A visibility condition requires exactly one of equals or not_equals."
            raise ValueError(msg)

    def matches(self, value: object) -> bool:
        return value == self.equals if self.equals is not None else value != self.not_equals


@dataclass(frozen=True, kw_only=True)
class _Field[P: Parameter]:
    tooltip: str | None = None
    visible_when: When | None = None
    persist: bool | str = False
    _name: str = field(init=False, repr=False)

    def __set_name__(self, owner: type, name: str) -> None:
        object.__setattr__(self, "_name", name)

    @overload
    def __get__(self, instance: None, owner: type) -> Self: ...

    @overload
    def __get__(self, instance: ReactiveParameters, owner: type) -> P: ...

    def __get__(self, instance: ReactiveParameters | None, owner: type) -> Self | P:
        if instance is None:
            return self
        # bind builds this entry using this field's parameter factory.
        return cast(P, instance._parameters[self._name])

    def build(self, name: str) -> P:
        raise NotImplementedError


@dataclass(frozen=True)
class ChoiceUpdate:
    """Replace a bound dropdown's choices and repair an unavailable selection."""

    target: str
    choices: tuple[str, ...]
    fallback: str
    visible: bool


@dataclass(frozen=True)
class IntegerSliderUpdate:
    """Apply integer slider bounds and visibility while keeping its selected value."""

    minimum: int
    maximum: int
    visible: bool
    soft_limits: bool

    def apply(self, parameter: ParameterInt) -> None:
        if not parameter.slider:
            msg = f"'{parameter.name}' is not a slider."
            raise ValueError(msg)
        before = (parameter.min_val, parameter.max_val, parameter.soft_limits)
        if parameter.min_val != self.minimum:
            parameter.min_val = self.minimum
        if parameter.max_val != self.maximum:
            parameter.max_val = self.maximum
        if parameter.soft_limits is not self.soft_limits:
            parameter.soft_limits = self.soft_limits
        _set_visibility(
            parameter,
            visible=self.visible,
            options_changed=before != (self.minimum, self.maximum, self.soft_limits),
        )


@dataclass(frozen=True, kw_only=True)
class Choice[N: ReactiveNode](_Field[ParameterString]):
    """Declare a string dropdown with engine-managed options."""

    choices: tuple[str, ...]
    default: str
    allow_custom: bool = False
    converter: Callable[[str], str] | None = None
    initially_hidden: bool = False
    on_value_changed: Callable[[N, str], ChoiceUpdate | None] | None = None

    def build(self, name: str) -> ParameterString:
        parameter = ParameterString(
            name=name,
            default_value=self.default,
            tooltip=self.tooltip,
            hide=True if self.initially_hidden else None,
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            converters=[self.converter] if self.converter is not None else None,
        )
        parameter.add_trait(Options(choices=list(self.choices), allow_custom=self.allow_custom))
        return parameter


@dataclass(frozen=True, kw_only=True)
class Toggle(_Field[ParameterBool]):
    """Declare a boolean input and property."""

    default: bool

    def build(self, name: str) -> ParameterBool:
        return ParameterBool(
            name=name,
            default_value=self.default,
            tooltip=self.tooltip,
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )


@dataclass(frozen=True)
class ArtifactInput(_Field[Parameter]):
    """Declare an input-only port for an artifact type."""

    artifact_type: str

    def build(self, name: str) -> Parameter:
        return Parameter(
            name=name,
            type=self.artifact_type,
            input_types=[self.artifact_type],
            tooltip=self.tooltip,
            allowed_modes={ParameterMode.INPUT},
        )


class ReactiveParameters:
    """A declaration on the class and a handle to live parameters once bound."""

    def __init__(self, node: ReactiveNode, parameters: dict[str, Parameter]) -> None:
        self._node = node
        self._parameters = parameters
        self._handlers: dict[str, Callable[[Any], None]] = {}

    def refresh(self, field_name: str) -> None:
        """Re-run a field's handler with its current value after external state changes."""
        if field_name not in self._handlers:
            msg = f"{type(self).__name__}.{field_name} has no value-change handler."
            raise ValueError(msg)
        self._handlers[field_name](self._node.get_parameter_value(field_name))

    def _bind_handler[N: ReactiveNode](
        self, field_name: str, node: N, handler: Callable[[N, str], ChoiceUpdate | None]
    ) -> Callable[[str], None]:
        def apply_handler(value: str) -> None:
            update = handler(node, value)
            if update is not None:
                self.apply_choice_update(update)

        self._handlers[field_name] = apply_handler
        return apply_handler

    def apply_choice_update(self, update: ChoiceUpdate) -> bool:
        """Apply choices and visibility; return whether a fallback value was written."""
        parameter = self._parameters.get(update.target)
        options = next(iter(parameter.find_elements_by_type(Options)), None) if parameter is not None else None
        if parameter is None or options is None:
            msg = f"{type(self).__name__}.{update.target} is not a bound dropdown."
            raise ValueError(msg)

        choices = list(update.choices)
        choices_changed = options.choices != choices
        if choices_changed:
            options.choices = choices

        _set_visibility(parameter, visible=update.visible, options_changed=choices_changed)
        current = self._node.get_parameter_value(parameter.name)
        if current in choices or current == update.fallback:
            return False
        self._node.set_parameter_value(parameter.name, update.fallback, emit_change=False)
        return True

    @classmethod
    def bind(cls, node: ReactiveNode, *, group: ParameterGroup | None = None) -> Self:
        """Register fresh controls and set their initial visibility.

        An optional group must already be attached to the node.
        """
        if group is not None and node.get_group_by_name_or_element_id(group.element_id) is not group:
            msg = f"Attach group '{group.name}' to the node before binding {cls.__name__}."
            raise ValueError(msg)

        fields = {
            name: value
            for base in reversed(cls.__mro__)
            for name, value in vars(base).items()
            if isinstance(value, _Field)
        }
        dependents: dict[str, list[tuple[str, When]]] = {}
        for name, declaration in fields.items():
            condition = declaration.visible_when
            if condition is None:
                continue
            if condition.source not in fields:
                msg = f"{cls.__name__}.{name} references unknown field '{condition.source}'."
                raise ValueError(msg)
            dependents.setdefault(condition.source, []).append((name, condition))

        parameters = {name: declaration.build(name) for name, declaration in fields.items()}
        for parameter in parameters.values():
            if group is not None:
                parameter.parent_element_name = group.element_id
            node.add_parameter(parameter)
        bound = cls(node, parameters)
        for name, declaration in fields.items():
            rules = dependents.get(name, [])
            handler = None
            if isinstance(declaration, Choice) and declaration.on_value_changed is not None:
                handler = bound._bind_handler(name, node, declaration.on_value_changed)
            if rules or declaration.persist is not False or handler is not None:
                node._bind_reactive_source(parameters[name], rules, declaration.persist, handler)
        return bound


class BackgroundBinding[Input, Output]:
    """Run the latest edit's work and apply its result if the input is still current."""

    def __init__(
        self,
        current_key: Callable[[], object],
        *,
        work: Callable[[Input], Output],
        apply: Callable[[Output], Callable[[], None] | None],
        key: Callable[[Input], object],
        snapshot: Callable[[Input], Input] | None,
        on_error: Callable[[Input, Exception], None] | None,
        work_async: Callable[[Input], Awaitable[Output]] | None = None,
    ) -> None:
        self._current_key = current_key
        self._work = work
        self._work_async = work_async
        self._apply = apply
        self._key = key
        self._snapshot = snapshot
        self._on_error = on_error
        self._generation = 0
        self._pending: asyncio.Task[None] | None = None

    def cancel(self) -> None:
        """Invalidate the current result and cancel its task, if any."""
        self._generation += 1
        previous = self._pending
        self._pending = None
        if previous is not None and not previous.done():
            previous.cancel()

    def start(self, value: Input) -> None:
        """Supersede the previous request and capture this edit's input."""
        self.cancel()
        captured = self._snapshot(value) if self._snapshot is not None else value
        key = self._key(captured)
        generation = self._generation
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._run_inline(captured, key, generation)
            return
        self._pending = loop.create_task(self._run(captured, key, generation))
        self._pending.add_done_callback(self._finished)

    async def wait(self) -> None:
        """Await the current job without cancelling it when the caller stops waiting."""
        if self._pending is not None:
            await asyncio.shield(self._pending)

    def _is_current(self, key: object, generation: int) -> bool:
        return generation == self._generation and key == self._current_key()

    def _apply_if_current(self, result: Output, key: object, generation: int) -> Callable[[], None] | None:
        if not self._is_current(key, generation):
            return None
        return self._apply(result)

    def _report_work_error(self, value: Input, error: Exception, key: object, generation: int) -> bool:
        if self._on_error is None:
            return False
        if self._is_current(key, generation):
            self._on_error(value, error)
        return True

    def _run_inline(self, value: Input, key: object, generation: int) -> None:
        try:
            result = self._work(value)
        except (ValueError, RuntimeError) as error:
            if not self._report_work_error(value, error, key, generation):
                raise
            return
        if (follow_up := self._apply_if_current(result, key, generation)) is not None:
            follow_up()

    async def _run(self, value: Input, key: object, generation: int) -> None:
        try:
            result = (
                await self._work_async(value) if self._work_async is not None else await to_thread(self._work, value)
            )
        except asyncio.CancelledError:
            raise
        except (ValueError, RuntimeError) as error:
            if not self._report_work_error(value, error, key, generation):
                raise
            return
        if (follow_up := self._apply_if_current(result, key, generation)) is not None:
            await to_thread(follow_up)

    def _finished(self, task: asyncio.Task[None]) -> None:
        if self._pending is task:
            self._pending = None
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Reactive background update failed", exc_info=error)


class ReactiveNode(SuccessFailureNode):
    """Route live edits to reactive groups bound during construction."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        self._reactive_updates: dict[str, Callable[[Any], None]] = {}
        self._value_observers: dict[str, list[Callable[[], None]]] = {}
        super().__init__(name, metadata)

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        super().after_value_set(parameter, value)
        if update := self._reactive_updates.get(parameter.name):
            update(value)
        for observer in self._value_observers.get(parameter.name, ()):
            observer()

    def observe_value_changes(self, parameter: Parameter, callback: Callable[[], None]) -> None:
        """Run a callback after any bound rule for an existing parameter's live edit."""
        if self.get_parameter_by_name(parameter.name) is not parameter:
            msg = f"'{parameter.name}' must be registered before observing it."
            raise ValueError(msg)
        self._value_observers.setdefault(parameter.name, []).append(callback)

    def bind_background[Input, Output](
        self,
        parameter: Parameter,
        *,
        work: Callable[[Input], Output],
        apply: Callable[[Output], Callable[[], None] | None],
        key: Callable[[Input], object],
        snapshot: Callable[[Input], Input] | None = None,
        on_error: Callable[[Input, Exception], None] | None = None,
        work_async: Callable[[Input], Awaitable[Output]] | None = None,
    ) -> BackgroundBinding[Input, Output]:
        """Bind an existing parameter to work and apply its result on the caller's loop.

        The async callback owns its cancellation. Without one, work is threaded
        on the loop. Callers without a running loop always use work inline.
        """
        if self.get_parameter_by_name(parameter.name) is not parameter or parameter.name in self._reactive_updates:
            msg = f"'{parameter.name}' must be registered and have no existing reactive binding."
            raise ValueError(msg)
        binding = BackgroundBinding(
            lambda: key(self.get_parameter_value(parameter.name)),
            work=work,
            apply=apply,
            key=key,
            snapshot=snapshot,
            on_error=on_error,
            work_async=work_async,
        )
        self._reactive_updates[parameter.name] = binding.start
        return binding

    def _bind_reactive_source(
        self,
        parameter: Parameter,
        rules: list[tuple[str, When]],
        persist: bool | str,
        handler: Callable[[Any], None] | None,
    ) -> None:
        if persist is True:
            key = f"_parameter_updates.{parameter.name}"
        elif persist is False:
            key = None
        else:
            key = persist

        def apply_visibility(value: Any) -> Any:
            for name, condition in rules:
                target = self.get_parameter_by_name(name)
                if target is not None:
                    _set_visibility(target, visible=condition.matches(value))
            return value

        def apply_live_edit(value: Any) -> None:
            if key is not None:
                self.metadata[key] = value
            apply_visibility(value)
            if handler is not None:
                handler(value)

        self._reactive_updates[parameter.name] = apply_live_edit
        if rules:
            # Saved values run converters and bypass after_value_set. Append after the
            # field's converters so the rule sees the converted value.
            parameter.add_converter(apply_visibility)
            initial = self.metadata.get(key, parameter.default_value) if key is not None else parameter.default_value
            apply_visibility(initial)
