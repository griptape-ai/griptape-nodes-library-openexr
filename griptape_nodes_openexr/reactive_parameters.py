"""Declare and bind small groups of reactive Griptape parameters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Self, cast, overload

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.traits.options import Options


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


@dataclass(frozen=True, kw_only=True)
class Choice(_Field[ParameterString]):
    """Declare a string dropdown with engine-managed options."""

    choices: tuple[str, ...]
    default: str
    allow_custom: bool = False
    converter: Callable[[str], str] | None = None

    def build(self, name: str) -> ParameterString:
        parameter = ParameterString(
            name=name,
            default_value=self.default,
            tooltip=self.tooltip,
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

    def __init__(self, parameters: dict[str, Parameter]) -> None:
        self._parameters = parameters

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
        for name, declaration in fields.items():
            rules = dependents.get(name, [])
            if rules or declaration.persist is not False:
                node._bind_reactive_source(parameters[name], rules, declaration.persist)
        return cls(parameters)


class ReactiveNode(SuccessFailureNode):
    """Route live edits to reactive groups bound during construction."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        self._reactive_updates: dict[str, Callable[[Any], None]] = {}
        super().__init__(name, metadata)

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        super().after_value_set(parameter, value)
        if update := self._reactive_updates.get(parameter.name):
            update(value)

    def _bind_reactive_source(self, parameter: Parameter, rules: list[tuple[str, When]], persist: bool | str) -> None:
        if persist is True:
            key = f"_parameter_updates.{parameter.name}"
        elif persist is False:
            key = None
        else:
            key = persist

        def apply_visibility(value: Any) -> Any:
            for name, condition in rules:
                target = self.get_parameter_by_name(name)
                hidden = not condition.matches(value)
                if target is not None and target.ui_options.get("hide") is not hidden:
                    target.update_ui_options({"hide": hidden})
            return value

        def apply_live_edit(value: Any) -> None:
            if key is not None:
                self.metadata[key] = value
            apply_visibility(value)

        self._reactive_updates[parameter.name] = apply_live_edit
        if rules:
            # Saved values run converters and bypass after_value_set. Append after the
            # field's converters so the rule sees the converted value.
            parameter.add_converter(apply_visibility)
            initial = self.metadata.get(key, parameter.default_value) if key is not None else parameter.default_value
            apply_visibility(initial)
