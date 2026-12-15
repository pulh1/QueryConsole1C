from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from .analysis import MatcherDefinition
from .bsl_rendering import bsl_string
from .decision_execution import BranchTarget, ErrorTarget, ExitTarget, TerminalTarget


_END = "$"


def validate_named_predicates(
    definitions: tuple[MatcherDefinition, ...],
    named_predicates: Mapping[tuple[str, ...], str],
) -> None:
    by_name: dict[str, tuple[str, ...]] = {}
    for definition in definitions:
        label, tokens = definition.label, definition.token_types
        if label in by_name:
            raise ValueError(f"duplicate matcher definition {label!r}")
        if not tokens:
            raise ValueError(f"matcher {label!r} has empty token set")
        if (label == _END and tokens != (_END,)) or (label != _END and _END in tokens):
            raise ValueError("reserved EOF matcher must map only '$' to '$'")
        by_name[label] = tokens
    for token_types, label in named_predicates.items():
        if by_name.get(label) != token_types:
            raise ValueError("named predicate must reference an exact matcher set")


def _predicate(variable: str, token_types: tuple[str, ...]) -> str:
    comparisons = tuple(
        f"{variable} = Неопределено"
        if token == _END
        else f"{variable} = {bsl_string(token)}"
        for token in token_types
    )
    if not comparisons:
        raise ValueError("decision predicate must not be empty")
    return comparisons[0] if len(comparisons) == 1 else f"({' Или '.join(comparisons)})"


def _syntax_error_line(indent: str, label: str, target: ErrorTarget) -> str:
    expected = target.expected
    offset = f", {target.probe_offset}" if target.probe_offset else ""
    if len(expected) == 1:
        token = "конец ввода" if expected[0] == _END else expected[0]
        return (
            f"{indent}ВызватьИсключениеСинтаксическаяОшибка("
            f"{bsl_string(token)}, Истина{offset});"
        )
    if 1 < len(expected) <= 3:
        rendered = ", ".join(
            "конец ввода" if token == _END else f'"{token}"'
            for token in expected
        )
        return (
            f"{indent}ВызватьИсключениеСинтаксическаяОшибкаОжидаемыеТокены("
            f"{bsl_string(rendered)}{offset});"
        )
    location = f", Ложь{offset}" if offset else ""
    return (
        f"{indent}ВызватьИсключениеСинтаксическаяОшибка("
        f"{bsl_string(label)}{location});"
    )


@dataclass(slots=True)
class BslDecisionEmitter:
    """BSL syntax for a decision whose branch bodies and jumps are already bound."""

    named_predicates: Mapping[tuple[str, ...], str]
    error_label: str
    state: str | None
    render_branch: Callable[[BranchTarget, str], list[str]]
    render_exit: Callable[[str], list[str]] | None
    indent_step = "\t"

    def probe(self, indent: str, offset: int) -> list[str]:
        return [f"{indent}ТокенРешения{offset} = ТипТокенаПросмотра({offset});"]

    def condition(
        self, indent: str, offset: int, token_types: tuple[str, ...], first: bool
    ) -> list[str]:
        variable = f"ТокенРешения{offset}"
        keyword = "Если" if first else "ИначеЕсли"
        label = self.named_predicates.get(token_types)
        predicate = (
            f"ТокенПринадлежитКлассу({variable}, {bsl_string(label)})"
            if label is not None
            else _predicate(variable, token_types)
        )
        return [f"{indent}{keyword} {predicate} Тогда"]

    def otherwise(self, indent: str) -> list[str]:
        return [f"{indent}Иначе"]

    def end_if(self, indent: str) -> list[str]:
        return [f"{indent}КонецЕсли;"]

    def terminal(self, indent: str, target: TerminalTarget) -> list[str]:
        if isinstance(target, ErrorTarget):
            return [_syntax_error_line(indent, self.error_label, target)]
        if isinstance(target, ExitTarget):
            if target.action in ("break", "finish_fold"):
                return [f"{indent}Прервать;"]
            if self.render_exit is None:
                raise ValueError(f"unexpected BSL decision exit {target.action!r}")
            return self.render_exit(indent)
        return self.render_branch(target, indent)

    def set_state(self, indent: str, entry: int) -> list[str]:
        assert self.state is not None
        return [f"{indent}{self.state} = {entry};"]

    def begin_entry(self, indent: str, entry: int) -> list[str]:
        assert self.state is not None
        return [f"{indent}Если {self.state} = {entry} Тогда"]
