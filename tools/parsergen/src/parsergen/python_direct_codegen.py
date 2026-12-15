from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from pprint import pformat
from typing import TYPE_CHECKING, Mapping

from .direct_render_analysis import (
    BranchTarget,
    DecisionSite,
    ErrorTarget,
    ExitTarget,
    ParserExecutionPlan,
    TerminalTarget,
    emit_decision,
)
from .model import Constant, IdentifierRef, Lexeme, NonterminalCall, SyntaxSymbol, Terminal
from .parser_ir import (
    AppendCollection,
    AssignConstant,
    BindScalar,
    CanonicalDecision,
    ConcatScalar,
    ConsumeKnownSymbol,
    ConstructNode,
    DiscardSymbol,
    Dispatch,
    DispatchValue,
    ExtendCollection,
    FoldLeftValue,
    IncrementScalar,
    LeftFold,
    Operation,
    OptionalBranch,
    ParseBranchValue,
    ParseSymbol,
    ParserIr,
    RepeatLoop,
    ResolvedRegion,
    ReturnConstant,
    UndefinedValue,
    WrapOptional,
    WrapValue,
    sequence_result,
)
from .recursion_plan import ContinuationLayout, IrSite, RecursiveCallSite, child_site
from .source_model import SourceGrammar

if TYPE_CHECKING:
    from .python_semantic_codegen import AstNodeSchema


PYTHON_SEMANTIC_BACKEND_ID = "python-semantic-direct-v1"


@dataclass(frozen=True, slots=True)
class _ConstructorSite:
    name: str
    ir_site: IrSite


@dataclass(frozen=True, slots=True)
class _LocalContinuationFinish:
    number: int
    layout: ContinuationLayout
    operation: Operation
    site: IrSite
    constructor_site: _ConstructorSite | None
    result: ConstructNode | int | None
    operations: tuple[Operation, ...]

    @property
    def alternative_site(self) -> IrSite:
        return IrSite(self.site.production, self.site.alternative, ())

    def operation_site(self, index: int) -> IrSite:
        return child_site(self.alternative_site, "operation", index)


_RenderBranch = Callable[[BranchTarget, str], list[str]]
_RenderExit = Callable[[str], list[str]]


@dataclass(slots=True)
class _PythonDecisionEmitter:
    """Render the tests and transfers chosen by the common traversal."""

    number: int
    branch: _RenderBranch
    on_exit: _RenderExit | None
    indent_step = "    "
    has_probe: bool = False

    def probe(self, indent: str, offset: int) -> list[str]:
        self.has_probe = True
        return [f"{indent}probe_{self.number} = self._type_at({offset})"]

    def condition(
        self, indent: str, offset: int, token_types: tuple[str, ...], first: bool
    ) -> list[str]:
        prefix = "if" if first else "elif"
        return [f"{indent}{prefix} probe_{self.number} in {token_types!r}:"]

    def otherwise(self, indent: str) -> list[str]:
        return [f"{indent}else:"]

    def end_if(self, indent: str) -> list[str]:
        return []

    def terminal(self, indent: str, target: TerminalTarget) -> list[str]:
        if isinstance(target, ErrorTarget):
            # A root ImmediateError is the only error without a preceding probe.
            actual = f", probe_{self.number}" if self.has_probe else ""
            return [f"{indent}self._syntax_error({target.expected!r}, {target.probe_offset}{actual})"]
        if isinstance(target, ExitTarget):
            if target.action in ("break", "finish_fold"):
                return [f"{indent}break"]
            if self.on_exit is None:
                raise ValueError(f"missing handler for {target.action}")
            return self.on_exit(indent) or [f"{indent}pass"]
        return self.branch(target, indent) or [f"{indent}pass"]

    def set_state(self, indent: str, entry: int) -> list[str]:
        return [f"{indent}state_{self.number} = {entry}"]

    def begin_entry(self, indent: str, entry: int) -> list[str]:
        return [f"{indent}if state_{self.number} == {entry}:"]


class _DirectPythonRenderer:
    def __init__(
        self,
        source: SourceGrammar,
        parser_ir: ParserIr,
        entrypoints: Mapping[str, str],
        schema: tuple[AstNodeSchema, ...],
        plan: ParserExecutionPlan,
    ) -> None:
        self.source = source
        self.parser_ir = parser_ir
        self.entrypoints = dict(entrypoints)
        self.schema = schema
        self.plan = plan
        self.production_names = {
            item.name: f"_p_{index:04d}"
            for index, item in enumerate(parser_ir.productions)
        }
        # Canonical matchers may share one label across several source aliases.
        # Retain every source name while merging repeated declarations as the
        # resolver does, with the same sorted token-set order used by the IR.
        identifier_types: dict[str, set[str]] = {}
        for definition in source.identifier_definitions:
            identifier_types.setdefault(definition.name, set()).update(definition.token_types)
        self.identifier_types = {
            name: tuple(sorted(tokens)) for name, tokens in identifier_types.items()
        }
        self.schema_by_name = {item.name: item for item in schema}
        # Grammar constructors are public module names. Keep dependencies in
        # distinct aliases, including when a constructor itself uses an alias.
        self._builtins = self._module_alias("builtins")
        self._dataclasses = self._module_alias("dataclasses")
        self.local_names: dict[tuple[IrSite, str, str], str] = {}
        self.used_local_names: set[str] = set()
        self._active_fold_accumulator: str | None = None
        self._recursion_sites = {call.site: call for call in plan.recursion_plan.sites}
        self._recursion_sites_by_production: dict[str, list[RecursiveCallSite]] = {}
        for call in self._recursion_sites.values():
            self._recursion_sites_by_production.setdefault(
                call.site.production, []
            ).append(call)
        self._continuation_finishes: dict[int, _LocalContinuationFinish] = {}
        self._continuation_site_numbers: dict[object, int] = {}
        self._rendering_operations: tuple[Operation, ...] = ()
        self._rendering_result: ConstructNode | int | None = None
        self._has_local_continuations = False

    def render(self) -> str:
        return "\n\n".join((self._render_prelude(), self._render_parser())) + "\n"

    def _module_alias(self, module: str) -> str:
        name = f"_parsergen_{module}"
        while name in self.schema_by_name:
            name += "_"
        return name

    def _render_prelude(self) -> str:
        lines = [
            "from __future__ import annotations",
            "",
            f"import builtins as {self._builtins}",
            f"import dataclasses as {self._dataclasses}",
            "from dataclasses import dataclass",
            "",
            "",
            f'PARSERGEN_BACKEND_ID = "{PYTHON_SEMANTIC_BACKEND_ID}"',
            "",
            "# <parsergen:artifact-metadata>",
            "# </parsergen:artifact-metadata>",
            "",
            "# <parsergen:source-span>",
            "@dataclass(frozen=True, slots=True)",
            "class SourceSpan:",
            "    start: int",
            "    end: int",
            "# </parsergen:source-span>",
        ]
        for node in self.schema:
            lines.extend(("", "", f"@{self._dataclasses}.dataclass(frozen=True, slots=True)", f"class {node.name}:"))
            for field in node.fields:
                lines.append(f"    {field.name}: {self._builtins}.object")
            lines.append("    span: SourceSpan")
        lines.extend(("", "", "AST_CLASSES = {"))
        lines.extend(f'    "{node.name}": {node.name},' for node in self.schema)
        lines.append("}")
        defaults = {
            node.name: tuple((field.name, field.category) for field in node.fields)
            for node in self.schema
        }
        lines.extend(("", f"NODE_DEFAULTS = {pformat(defaults, width=100, sort_dicts=True)}"))
        return "\n".join(lines)

    def _render_productions(self) -> str:
        return "\n\n".join(self._render_production(item) for item in self.parser_ir.productions)

    def _render_production(self, production) -> str:
        self.local_names = {}
        self.used_local_names = set()
        self._decision_names = count()
        production_calls = self._recursion_sites_by_production.get(production.name, ())
        local_calls = [
            call
            for call in production_calls
            if call.kind == "local_continuation"
        ]
        self._continuation_finishes = {}
        self._continuation_site_numbers = {
            call: index for index, call in enumerate(local_calls)
        }
        self._has_local_continuations = bool(local_calls)
        has_tail_loop = any(
            call.kind == "tail_loop" for call in production_calls
        )
        has_iteration_loop = has_tail_loop or self._has_local_continuations
        indent = "            " if has_iteration_loop else "        "
        body = [f"{indent}start = self._offset()"]
        if production.decision is None:
            if len(production.alternatives) != 1:
                raise ValueError("production alternatives require a canonical decision")
            alternative = production.alternatives[0]
            body.extend(self._render_alternative(
                alternative.operations, alternative.result_index,
                IrSite(production.name, alternative.index, ()), indent,
            ))
        else:
            body.extend(self._render_decision(
                DecisionSite(IrSite(production.name, None, ())),
                production.decision,
                indent,
                lambda target, level: self._render_alternative(
                    production.alternatives[target.index].operations,
                    target.result_index, target.body, level,
                ),
            ))
        if self._has_local_continuations and len(self._continuation_finishes) != len(local_calls):
            raise ValueError("direct renderer did not render every local continuation site")
        lines = [f"    def {self.production_names[production.name]}(self):"]
        if self._has_local_continuations:
            lines.append("        continuations = []")
            if len(local_calls) > 1:
                lines.append("        continuation_sites = []")
            for finish in self._continuation_finishes.values():
                lines.extend(self._render_continuation_finish(finish, "        "))
        if has_iteration_loop:
            lines.append("        while True:")
        lines.extend(body)
        if self._has_local_continuations:
            lines.extend(self._render_continuation_unwind("        "))
        self._has_local_continuations = False
        return "\n".join(lines)

    def _render_alternative(
        self,
        operations: tuple[Operation, ...],
        result_index: int | None,
        site: IrSite,
        indent: str,
    ) -> list[str]:
        self._rendering_operations = operations
        self._rendering_result = sequence_result(operations, result_index)
        body, constructor_site = self._render_sequence(operations, indent, site, None)
        result = self._result_expression(self._rendering_result, site, constructor_site, "start")
        if self._has_local_continuations:
            body.extend((f"{indent}result = {result}", f"{indent}break"))
        else:
            body.append(f"{indent}return {result}")
        return body

    def _result_expression(
        self,
        result: ConstructNode | int | None,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
        start: str,
    ) -> str:
        if isinstance(result, ConstructNode):
            if constructor_site is None:
                raise RuntimeError("branch constructor is missing")
            return self._freeze_expression(constructor_site, start)
        if result is None:
            return "None"
        return self._value_name(child_site(site, "operation", result))

    def _render_decision(
        self,
        site: DecisionSite,
        decision: CanonicalDecision,
        indent: str,
        branch: _RenderBranch,
        on_exit: _RenderExit | None = None,
    ) -> list[str]:
        # Physical copies need disjoint locals. Logical bindings always use
        # the original IR site, independently of traversal order.
        emitter = _PythonDecisionEmitter(next(self._decision_names), branch, on_exit)
        return emit_decision(self.plan.decisions[site], decision, indent, emitter)

    def _render_sequence(
        self,
        operations: tuple[Operation, ...],
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
        start: str = "start",
    ) -> tuple[list[str], _ConstructorSite | None]:
        lines: list[str] = []
        inherited = constructor_site
        for index, operation in enumerate(operations):
            if isinstance(operation, ConstructNode) and constructor_site is not inherited:
                # A new direct constructor closes the preceding local builder.
                # The enclosing sequence retains ownership of an inherited one.
                assert constructor_site is not None
                lines.append(f"{indent}{self._freeze_expression(constructor_site, start)}")
            operation_lines, constructor_site = self._render_operation(
                operation, indent, child_site(site, "operation", index), constructor_site
            )
            lines.extend(operation_lines)
        return lines, constructor_site

    def _render_operation(
        self,
        operation: Operation,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> tuple[list[str], _ConstructorSite | None]:
        value = self._value_name(site)
        call = self._recursion_sites.get(site)
        if call is None and isinstance(operation, (
            BindScalar, AppendCollection, ExtendCollection, ConcatScalar, IncrementScalar, WrapValue
        )):
            call = self._recursion_sites.get(child_site(site, "value", 0))
        if call is not None:
            if call.kind == "tail_loop":
                return [f"{indent}continue"], constructor_site
            if call.kind == "local_continuation":
                return self._render_local_continuation_push(
                    call, operation, site, constructor_site, indent
                ), constructor_site
        if isinstance(operation, ParseSymbol):
            if isinstance(operation.symbol, NonterminalCall):
                return [f"{indent}{value} = self.{self._production_name(operation.symbol.name)}()"], constructor_site
            expected, capture = self._terminal_parts(operation.symbol)
            return [f"{indent}{value} = self._consume({expected!r}, {capture!r})"], constructor_site
        if isinstance(operation, DiscardSymbol):
            if isinstance(operation.symbol, NonterminalCall):
                return [f"{indent}self.{self._production_name(operation.symbol.name)}()"], constructor_site
            expected, _ = self._terminal_parts(operation.symbol)
            return [f"{indent}self._consume({expected!r}, False)"], constructor_site
        if isinstance(operation, ConsumeKnownSymbol):
            expected, capture = self._terminal_parts(operation.symbol)
            if operation.capture_value:
                return [f"{indent}{value} = self._consume_known({expected!r}, {capture!r})"], constructor_site
            return [f"{indent}self._consume_known({expected!r}, False)"], constructor_site
        if isinstance(operation, ResolvedRegion):
            region = child_site(site, "region", 0)
            lines = self._render_sequence_result(
                operation.operations, None, None, indent, region, constructor_site,
            )
            result = (
                "None" if operation.result_index is None
                else self._value_name(child_site(region, "operation", operation.result_index))
            )
            lines.append(f"{indent}{value} = {result}")
            return lines, constructor_site
        if isinstance(operation, (Dispatch, OptionalBranch)):
            decision_site = DecisionSite(site)
            result = value if self.plan.decisions[decision_site].merge_result else None

            def render_branch(target: BranchTarget, level: str) -> list[str]:
                # A group merges the explicit slot even when the branch also
                # constructs a node for its side effects.
                lines = self._render_sequence_result(
                    operation.branches[target.index].operations, None,
                    None, level, target.body, constructor_site,
                )
                if result is not None:
                    assert target.result_index is not None
                    slot = child_site(target.body, "operation", target.result_index)
                    lines.append(f"{level}{result} = {self._value_name(slot)}")
                return lines

            def render_exit(level: str) -> list[str]:
                assert isinstance(operation, OptionalBranch)
                lines = self._render_sequence_result(
                    operation.exit_operations, None, None, level,
                    child_site(site, "exit", 0), constructor_site,
                )
                if result is not None:
                    lines.append(f"{level}{result} = None")
                return lines

            return self._render_decision(
                decision_site, operation.decision, indent, render_branch, render_exit
            ), constructor_site
        if isinstance(operation, RepeatLoop):
            position = self._control_name("repeat_position", site)
            lines = [f"{indent}while True:", f"{indent}    {position} = self._position"]
            lines.extend(self._render_decision(
                DecisionSite(site), operation.decision, indent + "    ",
                lambda target, level: self._render_sequence_result(
                    operation.branches[target.index].operations, None, None,
                    level, target.body, constructor_site,
                ),
            ))
            lines.extend(
                (
                    f"{indent}    if self._position == {position}:",
                    f"{indent}        raise {self._builtins}.RuntimeError('repeat branch did not advance parser cursor')",
                    f"{indent}{value} = None",
                )
            )
            return lines, constructor_site
        if isinstance(operation, WrapValue):
            return self._render_wrap_value(
                operation,
                value,
                indent,
                site,
                constructor_site,
            ), constructor_site
        if isinstance(operation, WrapOptional):
            return self._render_wrap_optional(
                operation,
                value,
                indent,
                site,
                constructor_site,
            ), constructor_site
        if isinstance(operation, LeftFold):
            return self._render_left_fold(operation, value, indent, site, constructor_site), constructor_site
        if isinstance(operation, (UndefinedValue, ReturnConstant)):
            return [f"{indent}{value} = {self._constant(operation.value)!r}"], constructor_site
        if isinstance(operation, ConstructNode):
            constructor = _ConstructorSite(operation.constructor, site)
            return self._construct_locals(constructor, indent), constructor
        if isinstance(operation, BindScalar):
            return self._render_binding(
                operation.value,
                f"{self._field_local(constructor_site, operation.property)} = {value}",
                indent,
                site,
                constructor_site,
            )
        if isinstance(operation, AppendCollection):
            property_name = "items" if operation.property is None else operation.property
            return self._render_binding(
                operation.value,
                f"{self._field_local(constructor_site, property_name)}.append({value})",
                indent,
                site,
                constructor_site,
            )
        if isinstance(operation, ExtendCollection):
            target = self._field_local(constructor_site, operation.property)
            return self._render_binding(
                operation.value,
                f"{target}.extend({value}.items if {self._builtins}.hasattr({value}, 'items') else {value}) if {value} is not None else None",
                indent,
                site,
                constructor_site,
            )
        if isinstance(operation, ConcatScalar):
            return self._render_binding(
                operation.value,
                f"{self._field_local(constructor_site, operation.property)} += {value}",
                indent,
                site,
                constructor_site,
            )
        if isinstance(operation, IncrementScalar):
            return self._render_binding(
                operation.value,
                f"{self._field_local(constructor_site, operation.property)} += 1",
                indent,
                site,
                constructor_site,
            )
        if isinstance(operation, AssignConstant):
            return [
                f"{indent}{self._field_local(constructor_site, operation.property)} = {self._constant(operation.value)!r}"
            ], constructor_site
        raise TypeError(
            f"direct renderer does not support {type(operation).__name__} before its task"
        )

    def _render_local_continuation_push(
        self,
        continuation: RecursiveCallSite,
        operation: Operation,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
        indent: str,
    ) -> list[str]:
        if continuation.layout is None:
            raise ValueError("local continuation is missing its layout")
        lines: list[str] = []
        if isinstance(operation, WrapValue):
            seed_lines, _ = self._render_operation(
                operation.seed,
                indent,
                child_site(site, "seed", 0),
                constructor_site,
            )
            lines.extend(seed_lines)
        number = self._continuation_site_numbers[continuation]
        existing = self._continuation_finishes.get(number)
        finish = _LocalContinuationFinish(
            number,
            continuation.layout,
            operation,
            site,
            constructor_site,
            self._rendering_result,
            self._rendering_operations,
        )
        if existing is not None and existing != finish:
            raise ValueError("local continuation site was rendered inconsistently")
        self._continuation_finishes[number] = finish
        saved = ", ".join(
            self._continuation_slot_expression(slot, finish)
            for slot in continuation.layout.slots
        )
        if len(continuation.layout.slots) == 1:
            saved += ","
        lines.append(f"{indent}continuations.append(({saved}))")
        if len(self._continuation_site_numbers) > 1:
            lines.append(f"{indent}continuation_sites.append({number!r})")
        return [*lines, f"{indent}continue"]

    def _continuation_slot_expression(
        self,
        slot,
        finish: _LocalContinuationFinish,
    ) -> str:
        if slot.kind == "span_start":
            return "start"
        if slot.kind == "operation_result":
            if slot.index is None:
                raise ValueError("operation-result continuation slot has no index")
            return self._value_name(finish.operation_site(slot.index))
        if slot.kind == "wrap_seed":
            if slot.index is None:
                raise ValueError("wrap-seed continuation slot has no index")
            return self._value_name(child_site(finish.operation_site(slot.index), "seed", 0))
        if slot.kind in {"builder_field", "collection_accumulator"}:
            property_name = self._continuation_field_property(slot, finish)
            return self._field_local(finish.constructor_site, property_name)
        if slot.kind == "fold_accumulator":
            raise ValueError("fold continuation is not supported by direct right recursion")
        raise TypeError(slot.kind)

    def _continuation_field_property(
        self,
        slot,
        finish: _LocalContinuationFinish,
    ) -> str:
        if slot.property is not None:
            return slot.property
        if slot.index is None:
            raise ValueError("builder continuation slot has no index")
        try:
            operation = finish.operations[slot.index]
        except IndexError as error:
            raise ValueError("continuation slot is outside its sequence") from error
        if not isinstance(
            operation,
            (
                BindScalar,
                AppendCollection,
                ExtendCollection,
                ConcatScalar,
                IncrementScalar,
                AssignConstant,
            ),
        ):
            raise ValueError("continuation slot does not name a builder operation")
        return (
            "items"
            if isinstance(operation, AppendCollection) and operation.property is None
            else operation.property
        )

    def _render_continuation_finish(
        self,
        finish: _LocalContinuationFinish,
        indent: str,
    ) -> list[str]:
        restored = [
            self._continuation_slot_expression(slot, finish)
            for slot in finish.layout.slots
        ]
        lines = [f"{indent}def finish_site_{finish.number}(saved, result):"]
        if not restored:
            pass
        elif len(restored) == 1:
            lines.append(f"{indent}    {restored[0]}, = saved")
        else:
            lines.append(f"{indent}    {', '.join(restored)} = saved")
        lines.extend(self._render_continuation_field_defaults(finish, indent + "    "))
        lines.extend(self._render_continuation_result_binding(finish, indent + "    "))
        lines.extend(self._render_continuation_suffix(finish, indent + "    "))
        result = self._result_expression(
            finish.result, finish.alternative_site, finish.constructor_site, "start"
        )
        lines.append(f"{indent}    return {result}")
        return lines

    def _render_continuation_field_defaults(
        self,
        finish: _LocalContinuationFinish,
        indent: str,
    ) -> list[str]:
        if finish.constructor_site is None:
            return []
        restored_properties = {
            self._continuation_field_property(slot, finish)
            for slot in finish.layout.slots
            if slot.kind in {"builder_field", "collection_accumulator"}
        }
        initial = {
            "scalar": "None",
            "collection": "[]",
            "concat": "\"\"",
            "increment": "0",
        }
        return [
            f"{indent}{self._field_local(finish.constructor_site, field.name)} = {initial[field.category]}"
            for field in self.schema_by_name[finish.constructor_site.name].fields
            if field.name not in restored_properties
        ]

    def _render_continuation_suffix(
        self,
        finish: _LocalContinuationFinish,
        indent: str,
    ) -> list[str]:
        lines: list[str] = []
        for index in finish.layout.suffix_indices:
            try:
                operation = finish.operations[index]
            except IndexError as error:
                raise ValueError("continuation suffix is outside its sequence") from error
            if not isinstance(operation, AssignConstant):
                raise ValueError("continuation suffix is not a constant assignment")
            lines.append(
                f"{indent}{self._field_local(finish.constructor_site, operation.property)} = {self._constant(operation.value)!r}"
            )
        return lines

    def _render_continuation_result_binding(
        self,
        finish: _LocalContinuationFinish,
        indent: str,
    ) -> list[str]:
        operation = finish.operation
        if isinstance(operation, BindScalar):
            return [
                f"{indent}{self._field_local(finish.constructor_site, operation.property)} = result"
            ]
        if isinstance(operation, AppendCollection):
            property_name = "items" if operation.property is None else operation.property
            return [
                f"{indent}{self._field_local(finish.constructor_site, property_name)}.append(result)"
            ]
        if isinstance(operation, ExtendCollection):
            target = self._field_local(finish.constructor_site, operation.property)
            return [
                f"{indent}{target}.extend(result.items if {self._builtins}.hasattr(result, 'items') else result) if result is not None else None"
            ]
        if isinstance(operation, ConcatScalar):
            return [
                f"{indent}{self._field_local(finish.constructor_site, operation.property)} += result"
            ]
        if isinstance(operation, IncrementScalar):
            return [
                f"{indent}{self._field_local(finish.constructor_site, operation.property)} += 1"
            ]
        if isinstance(operation, WrapValue):
            target = self._value_name(finish.site)
            seed = self._value_name(child_site(finish.site, "seed", 0))
            return [
                f"{indent}{target} = result",
                *self._render_wrap_apply(
                    target,
                    seed,
                    operation.property,
                    operation.prepend,
                    indent,
                ),
            ]
        if isinstance(operation, ParseSymbol):
            return [f"{indent}{self._value_name(finish.site)} = result"]
        if isinstance(operation, DiscardSymbol):
            return []
        raise TypeError(
            f"direct renderer cannot finish {type(operation).__name__} local continuation"
        )

    def _render_continuation_unwind(self, indent: str) -> list[str]:
        finishes = tuple(self._continuation_finishes.values())
        lines = [f"{indent}while continuations:", f"{indent}    saved = continuations.pop()"]
        if len(finishes) == 1:
            lines.append(f"{indent}    result = finish_site_0(saved, result)")
        else:
            lines.append(f"{indent}    continuation_site = continuation_sites.pop()")
            for index, finish in enumerate(finishes):
                prefix = "if" if index == 0 else "elif"
                lines.append(f"{indent}    {prefix} continuation_site == {finish.number!r}:")
                lines.append(
                    f"{indent}        result = finish_site_{finish.number}(saved, result)"
                )
            lines.extend(
                (
                    f"{indent}    else:",
                    f"{indent}        raise {self._builtins}.RuntimeError('unknown local continuation site')",
                )
            )
        lines.append(f"{indent}return result")
        return lines

    def _render_binding(
        self,
        bound_value: object,
        apply: str,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> tuple[list[str], _ConstructorSite | None]:
        if constructor_site is None:
            raise RuntimeError("semantic binding has no active constructor")
        if not isinstance(
            bound_value,
            (
                ParseSymbol,
                ConsumeKnownSymbol,
                UndefinedValue,
                ParseBranchValue,
                DispatchValue,
                FoldLeftValue,
            ),
        ):
            raise TypeError(
                f"direct renderer does not support {type(bound_value).__name__} bound values before its task"
            )
        lines = self._render_bound_value(bound_value, indent, site, constructor_site)
        lines.append(f"{indent}{apply}")
        return lines, constructor_site

    def _render_bound_value(
        self,
        bound_value: object,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> list[str]:
        value = self._value_name(site)
        if isinstance(bound_value, (ParseSymbol, ConsumeKnownSymbol, UndefinedValue)):
            lines, _ = self._render_operation(bound_value, indent, site, constructor_site)
            return lines
        if isinstance(bound_value, FoldLeftValue):
            if self._active_fold_accumulator is None:
                raise ValueError("fold-left value used outside LeftFold")
            return [f"{indent}{value} = {self._active_fold_accumulator}"]
        owner = child_site(site, "value", 0)
        if isinstance(bound_value, ParseBranchValue):
            return self._render_parse_branch_value(
                bound_value.operations, bound_value.result_index,
                value, indent, owner, constructor_site,
            )
        if isinstance(bound_value, DispatchValue):
            return self._render_decision(
                DecisionSite(owner), bound_value.decision, indent,
                lambda target, level: self._render_parse_branch_value(
                    bound_value.branches[target.index].value.operations,
                    target.result_index, value, level, target.body, constructor_site,
                ),
            )
        raise TypeError(type(bound_value))

    def _render_parse_branch_value(
        self,
        operations: tuple[Operation, ...],
        result_index: int | None,
        target: str,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> list[str]:
        if result_index is None:
            raise ValueError("parse value branch is missing a result")
        lines = self._render_sequence_result(
            operations, None, None, indent, site, constructor_site,
        )
        result = self._value_name(child_site(site, "operation", result_index))
        lines.append(f"{indent}{target} = {result}")
        return lines

    def _render_sequence_result(
        self,
        operations: tuple[Operation, ...],
        result_index: int | None,
        target: str | None,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
        *,
        start_override: str | None = None,
    ) -> list[str]:
        result = sequence_result(operations, result_index)
        start = start_override or self._control_name("branch_start", site)
        lines = (
            []
            if not isinstance(result, ConstructNode) or start_override is not None
            else [f"{indent}{start} = self._offset()"]
        )
        sequence_lines, branch_constructor = self._render_sequence(
            operations,
            indent,
            site,
            constructor_site,
            start,
        )
        lines.extend(sequence_lines)
        if target is not None or isinstance(result, ConstructNode):
            # A discarded branch still performs its observable constructor call.
            assign = f"{target} = " if target is not None else ""
            expression = self._result_expression(result, site, branch_constructor, start)
            lines.append(f"{indent}{assign}{expression}")
        return lines

    def _render_wrap_value(
        self,
        wrapped: WrapValue,
        target: str,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> list[str]:
        seed_site = child_site(site, "seed", 0)
        seed, _ = self._render_operation(
            wrapped.seed,
            indent,
            seed_site,
            constructor_site,
        )
        lines = list(seed)
        seed_value = self._value_name(seed_site)
        lines.extend(
            self._render_bound_value(
                wrapped.value,
                indent,
                site,
                constructor_site,
            )
        )
        lines.extend(self._render_wrap_apply(target, seed_value, wrapped.property, wrapped.prepend, indent))
        return lines

    def _render_wrap_optional(
        self,
        wrapped: WrapOptional,
        target: str,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> list[str]:
        seed_site = child_site(site, "seed", 0)
        lines, _ = self._render_operation(wrapped.seed, indent, seed_site, constructor_site)
        seed = self._value_name(seed_site)
        present = self._control_name("wrap_present", site)

        def render_branch(branch: BranchTarget, level: str) -> list[str]:
            body = self._render_sequence_result(
                wrapped.branches[branch.index].operations, branch.result_index,
                target, level, branch.body, constructor_site,
            )
            body.append(f"{level}{present} = True")
            return body

        lines.extend(self._render_decision(
            DecisionSite(site), wrapped.decision, indent, render_branch,
            lambda level: [f"{level}{present} = False", f"{level}{target} = {seed}"],
        ))
        lines.append(f"{indent}if {present}:")
        lines.extend(self._render_wrap_apply(
            target, seed, wrapped.property, wrapped.prepend, indent + "    "
        ))
        return lines

    def _render_wrap_apply(
        self,
        target: str,
        seed: str,
        property_name: str,
        prepend: bool,
        indent: str,
    ) -> list[str]:
        replacement = (
            f"({seed}, *({self._builtins}.getattr({target}, {property_name!r}) or ()))"
            if prepend
            else seed
        )
        return [f"{indent}{target} = {self._dataclasses}.replace({target}, **{{{property_name!r}: {replacement}}})"]

    def _render_left_fold(
        self,
        fold: LeftFold,
        target: str,
        indent: str,
        site: IrSite,
        constructor_site: _ConstructorSite | None,
    ) -> list[str]:
        accumulator = self._control_name("fold_accumulator", site)
        if fold.base_decision is None:
            base = fold.base_branches[0]
            lines = self._render_sequence_result(
                base.operations, base.result_index, accumulator, indent,
                child_site(site, "base_branch", 0), constructor_site, start_override="start",
            )
        else:
            lines = self._render_decision(
                DecisionSite(site, "fold_base"), fold.base_decision, indent,
                lambda branch, level: self._render_sequence_result(
                    fold.base_branches[branch.index].operations, branch.result_index,
                    accumulator, level, branch.body, constructor_site, start_override="start",
                ),
            )

        def render_step(branch: BranchTarget, level: str) -> list[str]:
            operations = fold.recursive_branches[branch.index].operations
            if not branch.update_accumulator:
                return self._render_sequence(operations, level, branch.body, constructor_site)[0]
            return self._render_sequence_result(
                operations, branch.result_index, accumulator, level, branch.body,
                constructor_site, start_override="start",
            )

        lines.append(f"{indent}while True:")
        previous = self._active_fold_accumulator
        self._active_fold_accumulator = accumulator
        try:
            lines.extend(self._render_decision(
                DecisionSite(site, "fold_step"), fold.recursive_decision, indent + "    ",
                render_step,
            ))
        finally:
            self._active_fold_accumulator = previous
        lines.append(f"{indent}{target} = {accumulator}")
        return lines

    @staticmethod
    def _control_name(kind: str, site: IrSite) -> str:
        path = "_".join(
            str(index) if step == "operation" else f"{step}{index}"
            for step, index in site.trail
        )
        return f"{kind}_{site.alternative}_{path}"

    def _construct_locals(self, site: _ConstructorSite, indent: str) -> list[str]:
        try:
            fields = self.schema_by_name[site.name].fields
        except KeyError as error:
            raise ValueError(f"unknown constructor {site.name!r}") from error
        initial = {
            "scalar": "None",
            "collection": "[]",
            "concat": "\"\"",
            "increment": "0",
        }
        return [
            f"{indent}{self._field_local(site, field.name)} = {initial[field.category]}"
            for field in fields
        ]

    def _freeze_expression(self, site: _ConstructorSite, start: str) -> str:
        fields = self.schema_by_name[site.name].fields
        values = [
            (
                f"{self._builtins}.tuple({self._field_local(site, field.name)})"
                if field.category == "collection"
                else self._field_local(site, field.name)
            )
            for field in fields
        ]
        values.append(f"SourceSpan({start}, self._end_offset({start}))")
        return f"{self._builtins}.globals()[{site.name!r}]({', '.join(values)})"

    def _field_local(self, site: _ConstructorSite | None, property_name: str) -> str:
        if site is None:
            raise RuntimeError("semantic binding has no active constructor")
        fields = self.schema_by_name[site.name].fields
        for field in fields:
            if field.name == property_name:
                return self._allocate_local(site, field.name)
        raise ValueError(f"unknown field {site.name}.{property_name}")

    def _allocate_local(
        self,
        site: _ConstructorSite,
        field_name: str,
        *,
        namespace: str = "field",
    ) -> str:
        key = (site.ir_site, namespace, field_name)
        existing = self.local_names.get(key)
        if existing is not None:
            return existing
        base = self._control_name("node", site.ir_site)
        suffix = field_name.casefold()
        if namespace != "field":
            suffix = f"{namespace}_{suffix}"
        base = f"{base}_{suffix}"
        local = base
        suffix = 2
        while local in self.used_local_names:
            local = f"{base}_{suffix}"
            suffix += 1
        self.used_local_names.add(local)
        self.local_names[key] = local
        return local

    def _render_parser(self) -> str:
        lines = [
            f"class GeneratedParseError({self._builtins}.ValueError):",
            "    def __init__(self, position, actual, expected):",
            "        self.position = position",
            "        self.actual = actual",
            f"        self.expected = {self._builtins}.tuple(expected)",
            f"        {self._builtins}.ValueError.__init__(self,",
            "            f\"unexpected {actual!r} at token {position}; expected {self.expected!r}\"",
            "        )",
            "",
            "",
            "class GeneratedParser:",
            "    def parse(self, tokens, entrypoint):",
            f"        self._tokens = {self._builtins}.tuple(tokens)",
            "        self._position = 0",
        ]
        for index, (entrypoint, production) in enumerate(self.entrypoints.items()):
            prefix = "if" if index == 0 else "elif"
            lines.extend(
                (
                    f"        {prefix} entrypoint == {entrypoint!r}:",
                    f"            result = self.{self._production_name(production)}()",
                )
            )
        lines.extend(
            (
                "        else:",
                f"            raise {self._builtins}.ValueError(f\"unknown entrypoint {{entrypoint!r}}\")",
                f"        if self._position != {self._builtins}.len(self._tokens):",
                "            self._syntax_error(('$',))",
                "        return result",
                "",
                "    def _consume(self, expected, capture):",
                "        actual = self._type_at(0)",
                "        if actual not in expected:",
                "            self._syntax_error(expected, 0, actual)",
                "        return self._consume_known(expected, capture)",
                "",
                "    def _consume_known(self, expected, capture):",
                f"        if self._position >= {self._builtins}.len(self._tokens):",
                "            self._syntax_error(expected, 0, '$')",
                "        token = self._tokens[self._position]",
                "        self._position += 1",
                "        if not capture:",
                "            return None",
                "        if capture == 'type':",
                "            return token.type",
                "        if capture == 'text':",
                "            return token.text",
                f"        value = {self._builtins}.getattr(token, 'value', None)",
                "        return token.text if value is None else value",
                "",
                "    def _type_at(self, offset):",
                "        index = self._position + offset",
                f"        if index >= {self._builtins}.len(self._tokens):",
                "            return '$'",
                "        return self._tokens[index].type",
                "",
                "    def _offset(self):",
                f"        if self._position < {self._builtins}.len(self._tokens):",
                "            return self._tokens[self._position].start",
                "        if self._tokens:",
                "            return self._tokens[-1].end",
                "        return 0",
                "",
                "    def _end_offset(self, start):",
                "        if self._position:",
                "            end = self._tokens[self._position - 1].end",
                "            if end >= start:",
                "                return end",
                "        return start",
                "",
                "    def _syntax_error(self, expected, offset=0, actual=None):",
                "        if actual is None:",
                "            actual = self._type_at(offset)",
                f"        position = {self._builtins}.min(self._position + offset, {self._builtins}.len(self._tokens))",
                "        raise GeneratedParseError(position, actual, expected)",
            )
        )
        lines.extend(("", *self._render_productions().splitlines()))
        return "\n".join(lines)

    def _terminal_parts(self, symbol: SyntaxSymbol) -> tuple[tuple[str, ...], str]:
        if isinstance(symbol, Terminal):
            return (symbol.token_type,), "type"
        if isinstance(symbol, Lexeme):
            return (symbol.text,), "type"
        if isinstance(symbol, Constant):
            return (symbol.token_type,), "value"
        if isinstance(symbol, IdentifierRef):
            try:
                return self.identifier_types[symbol.name], "text"
            except KeyError as error:
                raise ValueError(
                    f"unknown identifier definition {symbol.name!r}"
                ) from error
        raise TypeError(type(symbol))

    def _production_name(self, production: str) -> str:
        try:
            return self.production_names[production]
        except KeyError as error:
            raise ValueError(f"unknown production {production!r}") from error

    @classmethod
    def _value_name(cls, site: IrSite) -> str:
        return cls._control_name("value", site)

    @staticmethod
    def _constant(value: str) -> object:
        normalized = value.casefold()
        if normalized == "истина":
            return True
        if normalized == "ложь":
            return False
        if normalized == "неопределено":
            return None
        return value


def render_direct_python_module(
    source: SourceGrammar,
    parser_ir: ParserIr,
    entrypoints: Mapping[str, str],
    schema: tuple[AstNodeSchema, ...],
    plan: ParserExecutionPlan,
) -> str:
    return _DirectPythonRenderer(
        source,
        parser_ir,
        entrypoints,
        schema,
        plan,
    ).render()
