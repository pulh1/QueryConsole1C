from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import resources
import re

from .bsl_rendering import (
    bsl_string,
    normalize_newlines,
    validate_bsl_identifier,
    validate_bsl_member_name,
    validate_bsl_member_path,
)
from .canonical_bsl_decisions import BslDecisionEmitter, validate_named_predicates
from .direct_render_analysis import (
    BranchTarget,
    DecisionSite,
    ParserExecutionPlan,
    emit_decision,
    plan_execution,
    verify_execution_plan,
)
from .model import (
    Constant,
    IdentifierRef,
    Lexeme,
    NonterminalCall,
    SyntaxSymbol,
    Terminal,
)
from .parser_ir import (
    AlternativeIr,
    AppendCollection,
    AssignConstant,
    BindScalar,
    ConcatScalar,
    BoundValue,
    BranchIr,
    CanonicalDecision,
    ConsumeKnownSymbol,
    ConstructNode,
    Dispatch,
    DispatchValue,
    ExtendCollection,
    DiscardSymbol,
    FoldLeftValue,
    IncrementScalar,
    LeftFold,
    Operation,
    OptionalBranch,
    ParseBranchValue,
    ParseSymbol,
    ParserIr,
    ProductionIr,
    RepeatLoop,
    ResolvedRegion,
    ReturnConstant,
    WrapOptional,
    WrapValue,
    UndefinedValue,
    sequence_result,
)
from .recursion_plan import (
    IrSite,
    RecursiveCallSite,
    child_site,
)
from .generated_parser import GeneratedParser, empty_select_table
from .source_model import SourceGrammar
from .value_table_codec import ColumnKind, ValueColumn, ValueTable


_ENTRYPOINTS_MARKER = "// <parsergen:entrypoints>"
_ENTRY_RESULTS_MARKER = "// <parsergen:entry-results>"
_PRODUCTIONS_MARKER = "// <parsergen:productions>"
_LOOKAHEAD_MARKER = "{{LOOKAHEAD}}"
_END_TOKEN = "$"
_BSL_DECLARATION = re.compile(
    r"^(?:Функция|Процедура)\s+"
    r"([A-Za-zА-Яа-яЁё_][0-9A-Za-zА-Яа-яЁё_]*)\s*\(",
    re.MULTILINE | re.IGNORECASE,
)
_TEMPORARY = re.compile(r"Значение[1-9][0-9]*\Z", re.IGNORECASE)
_DECISION_TOKEN = re.compile(r"ТокенРешения[0-9]+\Z", re.IGNORECASE)
_TOKEN_CLASS_HELPER_NAME = "ТокенПринадлежитКлассу"
_TOKEN_CLASS_HELPER = """Функция ТокенПринадлежитКлассу(ТипТокена, ИмяКласса)
	СтруктураПоиска = Новый Структура("Тип, Идентификатор", ИмяКласса, ТипТокена);
	Возврат ОпределенияИдентификаторов.НайтиСтроки(СтруктураПоиска).Количество() > 0;
КонецФункции"""
_GENERATED_LOCALS = frozenset(
    item.casefold()
    for item in (
        "ЭлементКоллекции",
        "РезультатПродукции",
        "ЭтотУзел",
        "СтекПродолжений",
        "Продолжение",
        "ЭлементПродолжения",
    )
)


@dataclass(slots=True)
class _RecursionRendering:
    """Emission state for one production; eligibility belongs to RecursionPlan."""

    calls: dict[IrSite, RecursiveCallSite]
    tags: dict[RecursiveCallSite, int]
    frames: dict[RecursiveCallSite, tuple[AlternativeIr, Operation]] = field(
        default_factory=dict
    )
    consumed: set[IrSite] = field(default_factory=set)
    alternative: AlternativeIr | None = None
    values: list[str | None] = field(default_factory=list)


def generate_canonical_parser(
    source: SourceGrammar,
    parser_ir: ParserIr,
    entrypoints: Mapping[str, str],
    *,
    named_predicates: Mapping[tuple[str, ...], str] | None = None,
    plan: ParserExecutionPlan | None = None,
) -> GeneratedParser:
    if plan is None:
        plan = plan_execution(parser_ir)
    else:
        verify_execution_plan(parser_ir, plan)
    return _CanonicalBslGenerator(
        source,
        parser_ir,
        entrypoints,
        plan,
        named_predicates=named_predicates,
    ).generate()


class _CanonicalBslGenerator:
    def __init__(
        self,
        source: SourceGrammar,
        parser_ir: ParserIr,
        entrypoints: Mapping[str, str],
        plan: ParserExecutionPlan,
        *,
        named_predicates: Mapping[tuple[str, ...], str] | None = None,
    ) -> None:
        self._source = source
        self._ir = parser_ir
        self._plan = plan
        self._recursion_sites_by_production: dict[str, list[RecursiveCallSite]] = {}
        for call in self._plan.recursion_plan.sites:
            self._recursion_sites_by_production.setdefault(
                call.site.production, []
            ).append(call)
        self._entrypoints = entrypoints
        requested = dict(named_predicates or {})
        validate_named_predicates(parser_ir.matcher_definitions, requested)
        # Only identifier definitions populate the BSL lookup table. A raw
        # terminal or EOF can be a valid matcher without having a table row.
        classes: dict[str, set[str]] = {}
        for definition in source.identifier_definitions:
            classes.setdefault(definition.name, set()).update(definition.token_types)
        self._named_predicates = {
            tokens: name for tokens, name in requested.items()
            if classes.get(name) == set(tokens)
        }
        self._temporary = 0
        self._constructors: list[str] = []
        self._seen_constructors: set[str] = set()
        self._fold_left_values: list[str] = []
        self._active_node: str | None = None
        self._recursion_rendering: _RecursionRendering | None = None

    def generate(self) -> GeneratedParser:
        self._validate_inputs()
        module = _substitute_template(
            _load_template(),
            self._render_entrypoints(),
            self._render_entry_results(),
            self._render_productions(),
            self._ir.lookahead,
        )
        return GeneratedParser(
            module,
            empty_select_table(self._ir.lookahead),
            _identifier_table(self._source),
            tuple(self._constructors),
        )

    def _validate_inputs(self) -> None:
        self._validate_common_inputs()
        if not self._entrypoints:
            raise ValueError("entrypoint mapping must not be empty")
        production_names = {
            production.name
            for production in self._ir.productions
        }
        for entrypoint, production in self._entrypoints.items():
            validate_bsl_identifier(entrypoint, "entrypoint")
            if production not in production_names:
                raise ValueError(
                    f"entrypoint {entrypoint!r} references unknown "
                    f"production {production!r}"
                )
        module_symbols = self._validate_generated_symbols()
        # Template state, generated callables and the external constructor
        # provider must remain visible inside every generated production.
        module_symbols.add("ЭлементыМоделиЗапроса".casefold())
        module_symbols.update(
            matched.group(1).casefold()
            for matched in re.finditer(
                r"^Перем\s+([A-Za-zА-Яа-яЁё_][0-9A-Za-zА-Яа-яЁё_]*)\s*;",
                _load_template(), re.MULTILINE | re.IGNORECASE,
            )
        )
        for production in self._ir.productions:
            self._validate_parameters(production, module_symbols)

    def _validate_common_inputs(self) -> None:
        if self._source != self._ir.source_grammar:
            raise ValueError("source grammar does not match Parser IR")
        if self._ir.lookahead < 1:
            raise ValueError("Parser IR lookahead must be at least 1")
        for definition in self._source.identifier_definitions:
            if (
                definition.name == _END_TOKEN
                or _END_TOKEN in definition.token_types
            ):
                raise ValueError("reserved END token '$' cannot be generated")
        for production in self._ir.productions:
            validate_bsl_identifier(
                f"НеТерминал{production.name}",
                "generated production function",
            )

    def _validate_parameters(
        self, production: ProductionIr, module_symbols: set[str],
    ) -> None:
        observed: set[str] = set()
        for parameter in production.parameters:
            validate_bsl_identifier(
                parameter,
                f"production {production.name!r} formal parameter",
            )
            key = parameter.casefold()
            if key in observed:
                raise ValueError(
                    f"production {production.name!r} has duplicate "
                    f"formal parameter {parameter!r}"
                )
            if (
                key in _GENERATED_LOCALS
                or key in module_symbols
                or _TEMPORARY.fullmatch(parameter)
                or _DECISION_TOKEN.fullmatch(parameter)
            ):
                raise ValueError(
                    f"production {production.name!r} formal parameter "
                    f"{parameter!r} collides with generated local or module symbol"
                )
            observed.add(key)

    def _validate_generated_symbols(self) -> set[str]:
        symbols: list[tuple[str, str]] = []
        if self._named_predicates:
            symbols.append(
                (_TOKEN_CLASS_HELPER_NAME, "named token-set helper")
            )
        symbols.extend(
            (matched.group(1), "canonical template helper")
            for matched in _BSL_DECLARATION.finditer(_load_template())
        )
        symbols.extend(
            (f"НеТерминал{item.name}", f"production {item.name!r}")
            for item in self._ir.productions
        )
        for entrypoint in self._entrypoints:
            symbols.append((entrypoint, "exported entrypoint"))
            symbols.append(
                (_entry_result_name(entrypoint), "derived result function")
            )
        observed: dict[str, tuple[str, str]] = {}
        for name, origin in symbols:
            validate_bsl_identifier(name, origin)
            key = name.casefold()
            previous = observed.get(key)
            if previous is not None:
                raise ValueError(
                    "generated BSL symbol collision: "
                    f"{previous[0]!r} ({previous[1]}) and "
                    f"{name!r} ({origin})"
                )
            observed[key] = (name, origin)
        return set(observed)

    def _render_entrypoints(self) -> str:
        return "\r\n\r\n".join(
            f"Функция {name}(Текст) Экспорт\r\n"
            "\tЛексическийАнализатор."
            "УстановитьОбрабатываемыйТекст(Текст);\r\n"
            "\tУстановитьБуферТокенов();\r\n"
            f"\tВозврат {_entry_result_name(name)}();\r\n"
            "КонецФункции"
            for name in self._entrypoints
        )

    def _render_entry_results(self) -> str:
        return "\r\n\r\n".join(
            f"Функция {_entry_result_name(entrypoint)}()\r\n"
            "\tУстановитьТекущийТокен();\r\n"
            f"\tРезультат = НеТерминал{production}();\r\n"
            "\tЕсли ТипТокенаПросмотра(0) <> Неопределено Тогда\r\n"
            f"\t\tВызватьИсключениеСинтаксическаяОшибка({bsl_string(production)});\r\n"
            "\tКонецЕсли;\r\n"
            "\tВозврат Результат;\r\n"
            "КонецФункции"
            for entrypoint, production in self._entrypoints.items()
        )

    def _render_productions(self) -> str:
        productions = "\r\n\r\n".join(
            self._render_production(production)
            for production in self._ir.productions
        )
        if not self._named_predicates:
            return productions
        return normalize_newlines(_TOKEN_CLASS_HELPER) + "\r\n\r\n" + productions

    def _render_production(self, production: ProductionIr) -> str:
        self._temporary = 0
        parameters = ", ".join(
            f"{item} = Неопределено"
            for item in production.parameters
        )
        calls = {
            call.site: call
            for call in self._recursion_sites_by_production.get(production.name, ())
        }
        rendering = _RecursionRendering(
            calls=calls,
            tags={
                call: index
                for index, call in enumerate(
                    call for call in calls.values()
                    if call.kind == "local_continuation"
                )
            },
        )
        lines = [
            f"Функция НеТерминал{production.name}({parameters})",
            "\tРезультатПродукции = Неопределено;",
        ]
        if rendering.tags:
            lines.append("\tСтекПродолжений = Новый Массив;")
        body_indent = "\t\t" if calls else "\t"
        if calls:
            lines.append("\tПока Истина Цикл")

        def render_alternative(
            alternative: AlternativeIr, site: IrSite, indent: str
        ) -> list[str]:
            body = self._render_alternative(alternative, indent, site)
            if calls:
                body.append(f"{indent}Прервать;")
            return body

        previous = self._recursion_rendering
        self._recursion_rendering = rendering if calls else None
        try:
            if production.decision is None:
                alternative = production.alternatives[0]
                lines.extend(
                    render_alternative(
                        alternative,
                        IrSite(production.name, alternative.index, ()),
                        body_indent,
                    )
                )
            else:
                def render_branch(target: BranchTarget, indent: str) -> list[str]:
                    return render_alternative(
                        production.alternatives[target.index], target.body, indent
                    )

                lines.extend(
                    self._render_decision(
                        production.decision,
                        DecisionSite(IrSite(production.name, None, ())),
                        body_indent,
                        render_branch,
                    )
                )
        finally:
            self._recursion_rendering = previous
        if rendering.consumed != calls.keys():
            raise ValueError("canonical traversal did not consume every recursion site")
        if calls:
            lines.append("\tКонецЦикла;")
        if rendering.tags:
            lines.extend(self._render_continuation_unwind(rendering, "\t"))
        lines.extend(("\tВозврат РезультатПродукции;", "КонецФункции"))
        return "\r\n".join(lines)

    def _render_decision(
        self,
        decision: CanonicalDecision,
        site: DecisionSite,
        indent: str,
        render_branch: Callable[[BranchTarget, str], list[str]],
        render_exit: Callable[[str], list[str]] | None = None,
    ) -> list[str]:
        plan = self._plan.decisions[site]
        emitter = BslDecisionEmitter(
            self._named_predicates,
            site.owner.production,
            self._new_temporary() if plan.dispatch_entries else None,
            render_branch,
            render_exit,
        )
        return emit_decision(plan, decision, indent, emitter)

    def _render_continuation_push(
        self,
        call: RecursiveCallSite,
        operation: Operation,
        indent: str,
        site: IrSite,
    ) -> list[str]:
        rendering = self._recursion_rendering
        assert rendering is not None and rendering.alternative is not None
        alternative = rendering.alternative
        if call.layout is None:
            raise ValueError("local continuation plan is missing layout")
        # Register the actual IR operand during the same traversal that emits
        # its frame; tags were allocated once for the entire production.
        frame = (alternative, operation)
        if call in rendering.frames and rendering.frames[call] != frame:
            raise ValueError("continuation site was rendered inconsistently")
        rendering.frames[call] = frame
        wrap_seed: str | None = None
        seed_lines: list[str] = []
        if isinstance(operation, WrapValue):
            seed_lines, wrap_seed = self._render_operation(
                operation.seed, indent, child_site(site, "seed", 0)
            )
        lines = [
            *seed_lines,
            f"{indent}Продолжение = Новый Структура;",
            f'{indent}Продолжение.Вставить("Вид", {rendering.tags[call]});',
        ]
        result = sequence_result(alternative.operations, alternative.result_index)
        if isinstance(result, ConstructNode):
            lines.append(f'{indent}Продолжение.Вставить("Узел", ЭтотУзел);')
        for slot_index, slot in enumerate(call.layout.slots):
            expression = self._continuation_slot_expression(
                slot, alternative, rendering.values, wrap_seed
            )
            lines.append(
                f'{indent}Продолжение.Вставить("Слот{slot_index}", {expression});'
            )
        lines.extend(
            (
                f"{indent}СтекПродолжений.Добавить(Продолжение);",
                f"{indent}Продолжить;",
            )
        )
        return lines

    def _render_continuation_unwind(
        self, rendering: _RecursionRendering, indent: str
    ) -> list[str]:
        lines = [
            f"{indent}Пока СтекПродолжений.Количество() > 0 Цикл",
            (
                f"{indent}\tПродолжение = СтекПродолжений.Получить("
                "СтекПродолжений.Количество() - 1);"
            ),
            f"{indent}\tСтекПродолжений.Удалить(СтекПродолжений.Количество() - 1);",
        ]
        for call, tag in rendering.tags.items():
            alternative, operation = rendering.frames[call]
            keyword = "Если" if tag == 0 else "ИначеЕсли"
            lines.append(f"{indent}\t{keyword} Продолжение.Вид = {tag} Тогда")
            lines.extend(
                self._render_continuation_restore(
                    call, alternative, operation, indent + "\t\t"
                )
            )
        lines.extend(
            (
                f"{indent}\tИначе",
                f'{indent}\t\tВызватьИсключение "Неизвестное продолжение";',
                f"{indent}\tКонецЕсли;",
                f"{indent}КонецЦикла;",
            )
        )
        return lines

    def _render_continuation_restore(
        self,
        call: RecursiveCallSite,
        alternative: AlternativeIr,
        operation: Operation,
        indent: str,
    ) -> list[str]:
        assert call.layout is not None
        result = sequence_result(alternative.operations, alternative.result_index)
        lines: list[str] = []
        if isinstance(result, ConstructNode):
            lines.append(f"{indent}ЭтотУзел = Продолжение.Узел;")
        saved_result: str | None = None
        for slot_index, slot in enumerate(call.layout.slots):
            stored = f"Продолжение.Слот{slot_index}"
            if slot.kind in {"builder_field", "collection_accumulator"}:
                property_name = self._continuation_property(slot, alternative)
                target = (
                    "ЭтотУзел" if property_name is None
                    else f"ЭтотУзел.{property_name}"
                )
                lines.append(f"{indent}{target} = {stored};")
            elif slot.kind == "span_start":
                # BSL constructs the node before descent, preserving its start
                # token and constructor metadata in this frame-local object.
                lines.append(f"{indent}ЭтотУзел = {stored};")
            elif slot.kind == "operation_result":
                saved_result = stored
        lines.extend(
            self._render_continuation_result_binding(operation, call, indent)
        )
        site = IrSite(call.site.production, alternative.index, ())
        for index in call.layout.suffix_indices:
            suffix = alternative.operations[index]
            suffix_lines, _ = self._render_operation(
                suffix, indent, child_site(site, "operation", index)
            )
            lines.extend(suffix_lines)
        if isinstance(result, ConstructNode):
            lines.append(f"{indent}РезультатПродукции = ЭтотУзел;")
        elif saved_result is not None:
            lines.append(f"{indent}РезультатПродукции = {saved_result};")
        elif result is None:
            lines.append(f"{indent}РезультатПродукции = Неопределено;")
        return lines

    def _continuation_slot_expression(
        self,
        slot,
        alternative: AlternativeIr,
        values: list[str | None],
        wrap_seed: str | None,
    ) -> str:
        if slot.kind == "span_start":
            return "ЭтотУзел"
        if slot.kind == "operation_result":
            if slot.index is None or slot.index >= len(values):
                raise ValueError("continuation result slot is outside its prefix")
            value = values[slot.index]
            if value is None:
                raise ValueError("continuation result slot has no value")
            return value
        if slot.kind == "wrap_seed":
            if wrap_seed is None:
                raise ValueError("continuation wrap-seed slot has no value")
            return wrap_seed
        if slot.kind in {"builder_field", "collection_accumulator"}:
            property_name = self._continuation_property(slot, alternative)
            return (
                "ЭтотУзел"
                if property_name is None
                else f"ЭтотУзел.{property_name}"
            )
        raise TypeError(slot.kind)

    def _continuation_property(self, slot, alternative: AlternativeIr) -> str | None:
        if slot.property is not None:
            return slot.property
        if slot.index is None or slot.index >= len(alternative.operations):
            raise ValueError("continuation builder slot is outside its sequence")
        operation = alternative.operations[slot.index]
        if isinstance(operation, AppendCollection):
            return operation.property
        if isinstance(
            operation,
            (
                BindScalar,
                ExtendCollection,
                ConcatScalar,
                IncrementScalar,
                AssignConstant,
            ),
        ):
            return operation.property
        raise ValueError("continuation builder slot has no bound property")


    def _render_continuation_result_binding(
        self,
        operation: Operation,
        call: RecursiveCallSite,
        indent: str,
    ) -> list[str]:
        if isinstance(operation, BindScalar):
            return [f"{indent}ЭтотУзел.{operation.property} = РезультатПродукции;"]
        if isinstance(operation, AppendCollection):
            target = "ЭтотУзел" if operation.property is None else f"ЭтотУзел.{operation.property}"
            return [f"{indent}{target}.Добавить(РезультатПродукции);"]
        if isinstance(operation, ExtendCollection):
            return [
                f"{indent}Если РезультатПродукции <> Неопределено Тогда",
                f"{indent}\tДля Каждого ЭлементПродолжения Из РезультатПродукции Цикл",
                f"{indent}\t\tЭтотУзел.{operation.property}.Добавить(ЭлементПродолжения);",
                f"{indent}\tКонецЦикла;",
                f"{indent}КонецЕсли;",
            ]
        if isinstance(operation, ConcatScalar):
            return [
                f"{indent}ЭтотУзел.{operation.property} = ЭтотУзел.{operation.property} + РезультатПродукции;"
            ]
        if isinstance(operation, IncrementScalar):
            return [
                f"{indent}ЭтотУзел.{operation.property} = ЭтотУзел.{operation.property} + 1;"
            ]
        if isinstance(operation, WrapValue):
            assert call.layout is not None
            seed_index = next(
                (
                    index
                    for index, slot in enumerate(call.layout.slots)
                    if slot.kind == "wrap_seed"
                ),
                None,
            )
            if seed_index is None:
                raise ValueError("wrap continuation is missing its seed slot")
            validate_bsl_member_name(operation.property, "wrapped property")
            seed = f"Продолжение.Слот{seed_index}"
            binding = (
                f"РезультатПродукции.{operation.property}.Вставить(0, {seed});"
                if operation.prepend
                else f"РезультатПродукции.{operation.property} = {seed};"
            )
            return [f"{indent}{binding}"]
        if isinstance(operation, (ParseSymbol, DiscardSymbol)):
            return []
        raise TypeError(type(operation))

    def _render_alternative(
        self,
        alternative: AlternativeIr,
        indent: str,
        site: IrSite,
    ) -> list[str]:
        rendering = self._recursion_rendering
        if rendering is not None:
            rendering.alternative = alternative
        lines, value = self._render_branch_result(alternative, indent, site)
        if value is not None:
            lines.append(f"{indent}РезультатПродукции = {value};")
        return lines

    def _render_branch_result(
        self,
        branch: AlternativeIr | BranchIr,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str | None]:
        result = sequence_result(branch.operations, branch.result_index)
        lines, values, node = self._render_operations(
            branch.operations,
            indent,
            site,
            required_result_index=result if isinstance(result, int) else None,
        )
        if isinstance(result, ConstructNode):
            return lines, node
        if result is None:
            return lines, None
        value = values[result]
        if value is None:
            raise ValueError("transparent result operation has no value")
        return lines, value

    def _render_operations(
        self,
        operations: tuple[Operation, ...],
        indent: str,
        site: IrSite,
        *,
        required_result_index: int | None = None,
    ) -> tuple[list[str], list[str | None], str | None]:
        lines: list[str] = []
        values: list[str | None] = []
        local_node = None
        rendering = self._recursion_rendering
        if rendering is not None and not site.trail:
            rendering.values = values
        for index, operation in enumerate(operations):
            operation_site = child_site(site, "operation", index)
            call = (
                None
                if rendering is None
                else (
                    rendering.calls.get(operation_site)
                    or rendering.calls.get(child_site(operation_site, "value", 0))
                )
            )
            if call is not None:
                rendering.consumed.add(call.site)
                if call.kind == "tail_loop":
                    lines.append(f"{indent}Продолжить;")
                else:
                    lines.extend(
                        self._render_continuation_push(
                            call, operation, indent, operation_site
                        )
                    )
                # The site transfers control to the production loop. Its
                # semantic suffix belongs exclusively to the unwind frame.
                # Enclosing transparent regions still need value placeholders
                # while their unreachable result assignments are assembled.
                values.extend(["Неопределено"] * (len(operations) - index))
                break
            if isinstance(operation, DiscardSymbol):
                rendered = [f"{indent}{self._symbol_call(operation.symbol)};"]
                value = None
            elif isinstance(operation, ParseSymbol) and index != required_result_index:
                rendered = [f"{indent}{self._symbol_call(operation.symbol)};"]
                value = None
            else:
                # Nested builders must never overwrite a live enclosing node.
                # Bindings before a local constructor still use the parent.
                parent = self._active_node
                if isinstance(operation, ConstructNode) and local_node is None:
                    local_node = "ЭтотУзел" if parent is None else self._new_temporary()
                self._active_node = local_node or parent
                try:
                    rendered, value = self._render_operation(operation, indent, operation_site)
                finally:
                    self._active_node = parent
            lines.extend(rendered)
            values.append(value)
        return lines, values, local_node

    @property
    def _node(self) -> str:
        return self._active_node or "ЭтотУзел"

    def _render_operation(
        self,
        operation: Operation,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str | None]:
        if isinstance(operation, ParseSymbol):
            temporary = self._new_temporary()
            return (
                [
                    f"{indent}{temporary} = "
                    f"{self._symbol_call(operation.symbol)};"
                ],
                temporary,
            )
        if isinstance(operation, ConsumeKnownSymbol):
            temporary = (
                self._new_temporary() if operation.capture_value else None
            )
            lines = []
            if temporary is not None:
                lines.append(
                    f"{indent}{temporary} = "
                    f"{self._known_current_value(operation.symbol)};"
                )
            lines.append(f"{indent}УстановитьТекущийТокен();")
            return lines, temporary
        if isinstance(operation, ResolvedRegion):
            lines, values, _ = self._render_operations(
                operation.operations,
                indent,
                child_site(site, "region", 0),
                required_result_index=operation.result_index,
            )
            return (
                lines,
                None
                if operation.result_index is None
                else values[operation.result_index],
            )
        if isinstance(operation, UndefinedValue):
            return [], operation.value
        if isinstance(operation, ConstructNode):
            validate_bsl_identifier(operation.constructor, "constructor")
            self._record_constructor(operation.constructor)
            return (
                [
                    f"{indent}{self._node} = ЭлементыМоделиЗапроса."
                    f"{operation.constructor}(ТекущийТокен);"
                ],
                None,
            )
        if isinstance(operation, BindScalar):
            return self._render_binding(
                operation.property,
                operation.value,
                indent,
                child_site(site, "value", 0),
                append=False,
            )
        if isinstance(operation, AppendCollection):
            return self._render_binding(
                operation.property,
                operation.value,
                indent,
                child_site(site, "value", 0),
                append=True,
            )
        if isinstance(operation, ExtendCollection):
            lines, collection = self._render_bound_value(
                operation.value,
                indent,
                child_site(site, "value", 0),
            )
            validate_bsl_member_path(operation.property, "bound property")
            item = "ЭлементКоллекции"
            lines.extend(
                (
                    f"{indent}Если {collection} <> Неопределено Тогда",
                    f"{indent}\tДля Каждого {item} Из {collection} Цикл",
                    f"{indent}\t\t{self._node}.{operation.property}."
                    f"Добавить({item});",
                    f"{indent}\tКонецЦикла;",
                    f"{indent}КонецЕсли;",
                )
            )
            return lines, None
        if isinstance(operation, ConcatScalar):
            lines, expression = self._render_bound_value(
                operation.value,
                indent,
                child_site(site, "value", 0),
            )
            validate_bsl_member_name(operation.property, "bound property")
            lines.append(
                f"{indent}{self._node}.{operation.property} = "
                f"{self._node}.{operation.property} + {expression};"
            )
            return lines, None
        if isinstance(operation, IncrementScalar):
            if not isinstance(
                operation.value,
                (ParseSymbol, ConsumeKnownSymbol),
            ):
                raise ValueError(
                    "increment binding requires a direct parse symbol"
                )
            validate_bsl_member_name(operation.property, "bound property")
            if isinstance(operation.value, ParseSymbol):
                lines = [
                    f"{indent}{self._symbol_call(operation.value.symbol)};"
                ]
            else:
                lines, _ = self._render_operation(
                    operation.value,
                    indent,
                    child_site(site, "value", 0),
                )
            return (
                [
                    *lines,
                    f"{indent}{self._node}.{operation.property} = "
                    f"{self._node}.{operation.property} + 1;",
                ],
                None,
            )
        if isinstance(operation, AssignConstant):
            validate_bsl_member_name(operation.property, "bound property")
            return (
                [
                    f"{indent}{self._node}.{operation.property} = "
                    f"{operation.value};"
                ],
                None,
            )
        if isinstance(operation, ReturnConstant):
            return [], operation.value
        if isinstance(operation, (Dispatch, OptionalBranch)):
            return self._render_dispatch(operation, indent, site)
        if isinstance(operation, WrapOptional):
            return self._render_wrap_optional(operation, indent, site)
        if isinstance(operation, WrapValue):
            return self._render_wrap_value(operation, indent, site)
        if isinstance(operation, RepeatLoop):
            return self._render_repeat(operation, indent, site)
        if isinstance(operation, LeftFold):
            return self._render_left_fold(operation, indent, site)
        raise ValueError(
            f"unsupported canonical operation {type(operation).__name__}"
        )

    def _symbol_call(self, symbol: SyntaxSymbol) -> str:
        if not isinstance(symbol, NonterminalCall):
            return _symbol_call(symbol)
        return f"НеТерминал{symbol.name}({', '.join(symbol.arguments)})"

    def _known_current_value(self, symbol: SyntaxSymbol) -> str:
        if isinstance(symbol, (Terminal, Lexeme)):
            return "ТекущийТокен.Тип"
        if isinstance(symbol, Constant):
            return "ТекущийТокен.Значение"
        if isinstance(symbol, IdentifierRef):
            return "ТекущийТокен.Лексема"
        raise TypeError(type(symbol))

    def _render_binding(
        self,
        property_name: str | None,
        value: BoundValue,
        indent: str,
        site: IrSite,
        *,
        append: bool,
    ) -> tuple[list[str], None]:
        lines, expression = self._render_bound_value(value, indent, site)
        if append:
            if property_name is None:
                lines.append(f"{indent}{self._node}.Добавить({expression});")
            else:
                validate_bsl_member_name(property_name, "bound property")
                lines.append(
                    f"{indent}{self._node}.{property_name}."
                    f"Добавить({expression});"
                )
        else:
            if property_name is None:
                raise ValueError("scalar root binding is not supported")
            validate_bsl_member_name(property_name, "bound property")
            lines.append(
                f"{indent}{self._node}.{property_name} = {expression};"
            )
        return lines, None

    def _render_bound_value(
        self,
        value: BoundValue,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str]:
        if isinstance(value, (ParseSymbol, ConsumeKnownSymbol)):
            lines, result = self._render_operation(value, indent, site)
            assert result is not None
            return lines, result
        if isinstance(value, UndefinedValue):
            return [], value.value
        if isinstance(value, FoldLeftValue):
            if not self._fold_left_values:
                raise ValueError("fold-left value used outside LeftFold")
            return [], self._fold_left_values[-1]
        if isinstance(value, ParseBranchValue):
            lines, values, _ = self._render_operations(
                value.operations,
                indent,
                site,
                required_result_index=value.result_index,
            )
            result = values[value.result_index]
            if result is None:
                raise ValueError("bound branch result has no value")
            return lines, result
        if isinstance(value, DispatchValue):
            return self._render_dispatch_value(value, indent, site)
        raise TypeError(type(value))

    def _render_dispatch_value(
        self,
        dispatch: DispatchValue,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str]:
        result = self._new_temporary()

        def render_branch(target: BranchTarget, level: str) -> list[str]:
            lines, expression = self._render_bound_value(
                dispatch.branches[target.index].value, level, target.body
            )
            lines.append(f"{level}{result} = {expression};")
            return lines

        lines = self._render_decision(
            dispatch.decision, DecisionSite(site), indent, render_branch
        )
        return lines, result

    def _render_left_fold(
        self,
        fold: LeftFold,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str]:
        accumulator = self._new_temporary()

        def render_base(branch: BranchIr, body: IrSite, level: str) -> list[str]:
            lines, value = self._render_branch_result(branch, level, body)
            lines.append(
                f"{level}{accumulator} = {value if value is not None else 'Неопределено'};"
            )
            return lines

        if fold.base_decision is None:
            lines = render_base(
                fold.base_branches[0], child_site(site, "base_branch", 0), indent
            )
        else:
            lines = self._render_decision(
                fold.base_decision,
                DecisionSite(site, "fold_base"),
                indent,
                lambda target, level: render_base(
                    fold.base_branches[target.index], target.body, level
                ),
            )

        def render_step(target: BranchTarget, level: str) -> list[str]:
            branch = fold.recursive_branches[target.index]
            body, _, node = self._render_operations(branch.operations, level, target.body)
            if target.update_accumulator:
                assert node is not None
                body.append(f"{level}{accumulator} = {node};")
            return body

        lines.append(f"{indent}Пока Истина Цикл")
        self._fold_left_values.append(accumulator)
        try:
            lines.extend(
                self._render_decision(
                    fold.recursive_decision,
                    DecisionSite(site, "fold_step"),
                    indent + "\t",
                    render_step,
                )
            )
        finally:
            self._fold_left_values.pop()
        lines.append(f"{indent}КонецЦикла;")
        return lines, accumulator

    def _render_dispatch(
        self,
        dispatch: Dispatch | OptionalBranch,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str | None]:
        decision_site = DecisionSite(site)
        merge = self._plan.decisions[decision_site].merge_result
        result = self._new_temporary() if merge else None

        def render_branch(target: BranchTarget, level: str) -> list[str]:
            branch = dispatch.branches[target.index]
            body, values, _ = self._render_operations(
                branch.operations,
                level,
                target.body,
                required_result_index=target.result_index,
            )
            if result is not None:
                assert target.result_index is not None
                value = values[target.result_index]
                if value is None:
                    raise ValueError("dispatch branch result has no value")
                body.append(f"{level}{result} = {value};")
            return body

        def render_exit(level: str) -> list[str]:
            assert isinstance(dispatch, OptionalBranch)
            body, _, _ = self._render_operations(
                dispatch.exit_operations, level, child_site(site, "exit", 0)
            )
            if result is not None:
                body.append(f"{level}{result} = Неопределено;")
            return body

        lines = self._render_decision(
            dispatch.decision, decision_site, indent, render_branch, render_exit
        )
        return lines, result

    def _render_wrap_optional(
        self,
        optional: WrapOptional,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str]:
        seed_lines, seed_value = self._render_operation(
            optional.seed, indent, child_site(site, "seed", 0)
        )
        if seed_value is None:
            raise ValueError("returned-child decorator seed has no value")
        accumulator = self._new_temporary()
        present = self._new_temporary()
        branch_result = self._new_temporary()
        lines = [*seed_lines, f"{indent}{accumulator} = {seed_value};"]

        def render_branch(target: BranchTarget, level: str) -> list[str]:
            body, value = self._render_branch_result(
                optional.branches[target.index], level, target.body
            )
            if value is None:
                raise ValueError("returned-child decorator branch has no value")
            body.extend((
                f"{level}{branch_result} = {value};",
                f"{level}{present} = Истина;",
            ))
            return body

        lines.extend(
            self._render_decision(
                optional.decision,
                DecisionSite(site),
                indent,
                render_branch,
                lambda level: [f"{level}{present} = Ложь;"],
            )
        )
        validate_bsl_member_name(optional.property, "wrapped property")
        binding = (
            f"{branch_result}.{optional.property}.Вставить(0, {accumulator});"
            if optional.prepend
            else f"{branch_result}.{optional.property} = {accumulator};"
        )
        lines.extend(
            (
                f"{indent}Если {present} Тогда",
                f"{indent}\t{binding}",
                f"{indent}\t{accumulator} = {branch_result};",
                f"{indent}КонецЕсли;",
            )
        )
        return lines, accumulator

    def _render_wrap_value(
        self,
        wrapped: WrapValue,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], str]:
        seed_lines, seed_value = self._render_operation(
            wrapped.seed, indent, child_site(site, "seed", 0)
        )
        if seed_value is None:
            raise ValueError("returned-child decorator seed has no value")
        child_lines, child_value = self._render_bound_value(
            wrapped.value, indent, child_site(site, "value", 0)
        )
        validate_bsl_member_name(wrapped.property, "wrapped property")
        binding = (
            f"{child_value}.{wrapped.property}.Вставить(0, {seed_value});"
            if wrapped.prepend
            else f"{child_value}.{wrapped.property} = {seed_value};"
        )
        return (
            [
                *seed_lines,
                *child_lines,
                f"{indent}{binding}",
            ],
            child_value,
        )

    def _render_repeat(
        self,
        repeat: RepeatLoop,
        indent: str,
        site: IrSite,
    ) -> tuple[list[str], None]:
        def render_branch(target: BranchTarget, level: str) -> list[str]:
            body, _, _ = self._render_operations(
                repeat.branches[target.index].operations, level, target.body
            )
            return body

        lines = [f"{indent}Пока Истина Цикл"]
        lines.extend(
            self._render_decision(
                repeat.decision, DecisionSite(site), indent + "\t", render_branch
            )
        )
        lines.append(f"{indent}КонецЦикла;")
        return lines, None

    def _new_temporary(self) -> str:
        self._temporary += 1
        return f"Значение{self._temporary}"

    def _record_constructor(self, name: str) -> None:
        key = name.casefold()
        if key in self._seen_constructors:
            return
        self._seen_constructors.add(key)
        self._constructors.append(name)


def _load_template() -> str:
    return normalize_newlines(
        resources.files("parsergen")
        .joinpath("templates/canonical_parser_module.bsl")
        .read_text(encoding="utf-8")
    )


def _substitute_template(
    template: str,
    entrypoints: str,
    entry_results: str,
    productions: str,
    lookahead: int,
) -> str:
    replacements = (
        (_ENTRYPOINTS_MARKER, entrypoints),
        (_ENTRY_RESULTS_MARKER, entry_results),
        (_PRODUCTIONS_MARKER, productions),
        (_LOOKAHEAD_MARKER, str(lookahead)),
    )
    result = template
    for marker, replacement in replacements:
        if result.count(marker) != 1:
            raise ValueError(
                f"canonical template marker {marker!r} must occur once"
            )
        result = result.replace(marker, replacement)
    return normalize_newlines(result)


def _identifier_table(source: SourceGrammar) -> ValueTable:
    rows = tuple(
        (definition.name, token)
        for definition in source.identifier_definitions
        for token in definition.token_types
    )
    return ValueTable(
        (
            ValueColumn("Тип", ColumnKind.STRING),
            ValueColumn("Идентификатор", ColumnKind.STRING),
        ),
        rows,
    )


def _symbol_call(symbol: SyntaxSymbol) -> str:
    if isinstance(symbol, Terminal):
        return f"Терминал({bsl_string(symbol.token_type)})"
    if isinstance(symbol, Lexeme):
        return f"Лексема({bsl_string(symbol.text)})"
    if isinstance(symbol, Constant):
        return f"Константа({bsl_string(symbol.token_type)})"
    if isinstance(symbol, IdentifierRef):
        return f"Идентификатор({bsl_string(symbol.name)})"
    if isinstance(symbol, NonterminalCall):
        return f"НеТерминал{symbol.name}({', '.join(symbol.arguments)})"
    raise TypeError(type(symbol))


def _entry_result_name(entrypoint: str) -> str:
    established = {
        "Разобрать": "РезультатРазбора",
        "РазобратьВыражение": "РезультатРазбораВыражения",
    }
    return established.get(entrypoint, f"Результат{entrypoint}")
