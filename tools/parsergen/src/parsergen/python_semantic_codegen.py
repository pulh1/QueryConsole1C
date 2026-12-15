from __future__ import annotations

from dataclasses import dataclass
import keyword
from typing import Mapping

from .direct_render_analysis import ParserExecutionPlan, plan_execution, verify_execution_plan
from .model import NonterminalCall
from .parser_ir import (
    AppendCollection,
    AssignConstant,
    BindScalar,
    BoundValue,
    ConcatScalar,
    ConstructNode,
    Dispatch,
    DispatchValue,
    ExtendCollection,
    IncrementScalar,
    LeftFold,
    Operation,
    OptionalBranch,
    ParseBranchValue,
    ParserIr,
    RepeatLoop,
    ResolvedRegion,
    WrapOptional,
    WrapValue,
)
from .recursion_plan import IrSite, child_site
from .result_analysis import ResultAnalysis, analyze_results
from .source_model import (
    SourceBinding,
    SourceGrammar,
    SourceGroup,
    SourceOptional,
    SourceRepeat,
)


@dataclass(frozen=True, slots=True)
class AstFieldSchema:
    name: str
    category: str


@dataclass(frozen=True, slots=True)
class AstNodeSchema:
    name: str
    fields: tuple[AstFieldSchema, ...]


@dataclass(frozen=True, slots=True)
class GeneratedPythonSemanticParser:
    module_text: str
    ast_schema: tuple[AstNodeSchema, ...]


_RESERVED_CLASSES = frozenset(
    {
        "AST_CLASSES",
        "DECISIONS",
        "ENTRYPOINTS",
        "GeneratedParseError",
        "GeneratedParser",
        "NODE_DEFAULTS",
        "PARSERGEN_BACKEND_ID",
        "PRODUCTIONS",
        "SourceSpan",
        "_Builder",
        "_Frame",
    }
)
_RESERVED_FIELDS = frozenset({"items", "span"})


def generate_python_semantic_parser(
    source: SourceGrammar,
    parser_ir: ParserIr,
    entrypoints: Mapping[str, str],
    *,
    plan: ParserExecutionPlan | None = None,
) -> GeneratedPythonSemanticParser:
    """Generate Python AST classes from canonical semantic Parser IR."""
    if source != parser_ir.source_grammar:
        raise ValueError("source grammar does not match Parser IR")
    _validate_python_call_contract(source)
    _validate_entrypoints(parser_ir, entrypoints)
    if plan is None:
        plan = plan_execution(parser_ir)
    else:
        verify_execution_plan(parser_ir, plan)
    results = analyze_results(parser_ir, plan)
    schema = _SchemaBuilder(parser_ir, results).build()
    from .python_direct_codegen import render_direct_python_module

    module_text = render_direct_python_module(source, parser_ir, entrypoints, schema, plan)
    # Deep plans can hit either Python's static block limit (nested loops)
    # or its indentation limit. Include method and loop scaffolding, and let
    # the running compiler decide only for unusually deep generated code.
    if "\n" + "    " * 20 in module_text:
        try:
            compile(module_text, "<generated-semantic-parser>", "exec", dont_inherit=True)
        except SyntaxError as error:
            raise ValueError(
                f"Python target cannot compile the execution plan at line {error.lineno}: {error.msg}"
            ) from error
    return GeneratedPythonSemanticParser(module_text, schema)


def _generate_direct_python_semantic_parser(
    source: SourceGrammar,
    parser_ir: ParserIr,
    entrypoints: Mapping[str, str],
) -> GeneratedPythonSemanticParser:
    """Private compatibility seam for direct-renderer tests."""
    return generate_python_semantic_parser(source, parser_ir, entrypoints)


def _validate_python_call_contract(source: SourceGrammar) -> None:
    """Reject opaque call state before schema discovery or direct rendering."""
    def has_arguments(value: object) -> bool:
        if isinstance(value, NonterminalCall):
            return bool(value.arguments)
        if isinstance(value, SourceBinding):
            return has_arguments(value.value)
        if isinstance(value, (SourceOptional, SourceRepeat)):
            return has_arguments(value.body)
        if isinstance(value, SourceGroup):
            return any(
                has_arguments(item)
                for alternative in value.alternatives
                for item in alternative.body.items
            )
        return False

    if any(production.parameters for production in source.productions) or any(
        has_arguments(item)
        for production in source.productions
        for alternative in production.alternatives
        for item in alternative.body.items
    ):
        raise ValueError(
            "Python target does not support production parameters "
            "or nonterminal call arguments"
        )


def _validate_entrypoints(
    parser_ir: ParserIr,
    entrypoints: Mapping[str, str],
) -> None:
    if not entrypoints:
        raise ValueError("entrypoint mapping must not be empty")
    productions = {item.name for item in parser_ir.productions}
    for name, production in entrypoints.items():
        if not name:
            raise ValueError("entrypoint name must not be empty")
        if production not in productions:
            raise ValueError(
                f"entrypoint {name!r} references unknown production {production!r}"
            )


class _SchemaBuilder:
    def __init__(self, parser_ir: ParserIr, results: ResultAnalysis) -> None:
        self.parser_ir = parser_ir
        self.results = results
        self.fields: dict[str, list[AstFieldSchema]] = {}
        self.bindings: list[tuple[str | None, str | None, str]] = []

    def build(self) -> tuple[AstNodeSchema, ...]:
        for production in self.parser_ir.productions:
            for alternative in production.alternatives:
                site = IrSite(production.name, alternative.index, ())
                self._sequence(site, alternative.operations, None)

        # A decorator can refer to a class declared later. Preserve declaration
        # order for classes and encounter order for their fields independently.
        for owner, name, category in self.bindings:
            self._field(owner, name, category)
        return tuple(AstNodeSchema(name, tuple(fields)) for name, fields in self.fields.items())

    def _sequence(
        self, site: IrSite, operations: tuple[Operation, ...], active: str | None,
    ) -> None:
        for index, op in enumerate(operations):
            if isinstance(op, ConstructNode):
                self._constructor(op.constructor)
                active = op.constructor
            else:
                self._operation(child_site(site, "operation", index), op, active)

    def _operation(
        self, site: IrSite, op: Operation | BoundValue, active: str | None,
    ) -> None:
        if isinstance(op, (BindScalar, AssignConstant)):
            self.bindings.append((active, op.property, "scalar"))
        elif isinstance(op, (AppendCollection, ExtendCollection)):
            self.bindings.append((active, op.property, "collection"))
        elif isinstance(op, ConcatScalar):
            self.bindings.append((active, op.property, "concat"))
        elif isinstance(op, IncrementScalar):
            self.bindings.append((active, op.property, "increment"))

        if isinstance(op, (WrapOptional, WrapValue)):
            self._operation(child_site(site, "seed", 0), op.seed, active)
        if isinstance(op, (
            BindScalar, AppendCollection, ExtendCollection, ConcatScalar, IncrementScalar, WrapValue,
        )):
            self._operation(child_site(site, "value", 0), op.value, active)
        elif isinstance(op, ParseBranchValue):
            self._sequence(site, op.operations, active)
        elif isinstance(op, DispatchValue):
            for index, branch in enumerate(op.branches):
                self._sequence(child_site(site, "value_branch", index), branch.value.operations, active)
        elif isinstance(op, ResolvedRegion):
            self._sequence(child_site(site, "region", 0), op.operations, active)
        elif isinstance(op, (Dispatch, OptionalBranch, RepeatLoop, WrapOptional)):
            for index, branch in enumerate(op.branches):
                self._sequence(child_site(site, "branch", index), branch.operations, active)
            if isinstance(op, OptionalBranch):
                self._sequence(child_site(site, "exit", 0), op.exit_operations, active)
        elif isinstance(op, LeftFold):
            for index, branch in enumerate(op.base_branches):
                self._sequence(child_site(site, "base_branch", index), branch.operations, active)
            for index, branch in enumerate(op.recursive_branches):
                self._sequence(child_site(site, "recursive_branch", index), branch.operations, active)

        if isinstance(op, (WrapOptional, WrapValue)):
            category = "collection" if op.prepend else "scalar"
            for target in sorted(self.results.wrap_targets[site]):
                self.bindings.append((target, op.property, category))

    def _constructor(self, name: str) -> None:
        _validate_identifier(name, "constructor")
        if name in _RESERVED_CLASSES:
            raise ValueError(f"constructor name is reserved: {name}")
        self.fields.setdefault(name, [])

    def _field(self, constructor: str | None, name: str | None, category: str) -> None:
        if constructor is None:
            raise ValueError("semantic binding has no active constructor")
        root_collection = name is None
        if name is None:
            name = "items"
        _validate_identifier(name, "field")
        fields = self.fields[constructor]
        existing = next((item for item in fields if item.name == name), None)
        if existing is not None:
            if existing.category != category:
                raise ValueError(
                    f"field {constructor}.{name} has incompatible binding categories"
                )
            return
        if name in _RESERVED_FIELDS and not root_collection:
            raise ValueError(f"field name is reserved: {name}")
        fields.append(AstFieldSchema(name, category))


def _validate_identifier(value: str, label: str) -> None:
    if (
        not value.isidentifier()
        or keyword.iskeyword(value)
        or (value.startswith("__") and value.endswith("__"))
    ):
        raise ValueError(f"{label} is not a valid Python identifier: {value!r}")
