from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass, replace
import sys
from unittest.mock import patch

import pytest

from parsergen.analysis import compute_analysis
from parsergen.canonical_bsl_codegen import generate_canonical_parser
from parsergen.decision_dag import CommitAlternative, ImmediateError
from parsergen.grammar_parser import parse_grammar, parse_source_grammar
from parsergen.lowering import lower_source_grammar
from parsergen.direct_render_analysis import DecisionSite, ExecutionProfile, plan_execution
from parsergen.recursion_plan import (
    ContinuationSlot,
    IrSite,
    ResultFlowFact,
)
from parsergen.parser_ir import (
    AssignConstant,
    ConsumeKnownSymbol,
    Dispatch,
    OptionalBranch,
    RepeatLoop,
    ResolvedRegion,
    UndefinedValue,
    WrapOptional,
    build_parser_ir,
)
from parsergen.python_semantic_codegen import generate_python_semantic_parser
from parsergen.resolver import resolve_grammar
from tests.test_direct_render_analysis import _diamonds


@dataclass(frozen=True)
class Token:
    type: str
    text: str = ""
    start: int = 0
    end: int = 0
    value: object | None = None


class CountingToken:
    def __init__(self, value: object) -> None:
        self.type = "NUMBER"
        self.text = str(value)
        self.start = 0
        self.end = 0
        self._value = value
        self.value_reads = 0

    @property
    def value(self) -> object:
        self.value_reads += 1
        return self._value


class ProgressProbeToken:
    def __init__(self) -> None:
        self.text = ""
        self.start = 0
        self.end = 0
        self._type_reads = 0

    @property
    def type(self) -> str:
        self._type_reads += 1
        return "A" if self._type_reads <= 2 else "$"


def _shape(value: object) -> object:
    if is_dataclass(value):
        return (
            type(value).__name__,
            tuple((field.name, _shape(getattr(value, field.name))) for field in fields(value)),
        )
    if isinstance(value, tuple):
        return tuple(_shape(item) for item in value)
    return value


def _execute(
    module_text: str,
    tokens: list[Token],
    entrypoint: str = "start",
) -> tuple[dict[str, object], object]:
    namespace: dict[str, object] = {}
    exec(compile(module_text, "<semantic-parser>", "exec"), namespace)
    result = namespace["GeneratedParser"]().parse(tokens, entrypoint)
    return namespace, result


def _execute_without_parse(module_text: str) -> dict[str, object]:
    namespace: dict[str, object] = {}
    exec(compile(module_text, "<semantic-parser>", "exec"), namespace)
    return namespace


def _generate(
    grammar: str,
    *,
    k: int = 1,
    entrypoints: dict[str, str] | None = None,
):
    parsed = parse_grammar(grammar, "direct-runtime-test.grammar")
    assert parsed.diagnostics == () and parsed.grammar is not None
    assert parsed.source_grammar is not None and parsed.lowering is not None
    resolved = resolve_grammar(parsed.grammar)
    assert resolved.diagnostics == () and resolved.grammar is not None
    mapping = {"start": "S"} if entrypoints is None else entrypoints
    parser_ir = build_parser_ir(
        parsed.source_grammar,
        parsed.lowering,
        resolved.grammar,
        compute_analysis(resolved.grammar, k, tuple(mapping.values())),
        entrypoint_productions=tuple(mapping.values()),
    )
    direct = generate_python_semantic_parser(
        parsed.source_grammar,
        parser_ir,
        mapping,
    )
    return direct, parser_ir, parsed.source_grammar


def _generate_legacy_group_wrap(source: str):
    parsed = parse_source_grammar(source, "legacy-group-wrap.grammar")
    assert parsed.diagnostics == ()
    assert parsed.grammar is not None
    rejected_lowering = lower_source_grammar(parsed.grammar)
    assert tuple(
        (diagnostic.code, diagnostic.message)
        for diagnostic in rejected_lowering.diagnostics
    ) == (
        (
            "BIND210",
            "returned-child decorator requires one seed and one semantic child",
        ),
    )
    lowering = replace(rejected_lowering, diagnostics=())
    resolved = resolve_grammar(lowering.grammar)
    assert resolved.grammar is not None
    with patch(
        "parsergen.parser_ir_optimization.optimize_parser_ir",
        side_effect=lambda parser_ir: parser_ir,
    ), patch(
        "parsergen.parser_ir.lower_source_grammar",
        return_value=lowering,
    ):
        parser_ir = build_parser_ir(
            parsed.grammar,
            lowering,
            resolved.grammar,
            compute_analysis(resolved.grammar, 1, ("S",)),
            entrypoint_productions=("S",),
        )
    return generate_python_semantic_parser(
        parsed.grammar,
        parser_ir,
        {"start": "S"},
    )


def test_direct_module_compiles_and_preserves_runtime_shape() -> None:
    direct, _, _ = _generate("<S> ::= ITEM")
    direct_namespace, direct_result = _execute(direct.module_text, [Token("ITEM")])

    assert _shape(direct_result) is None
    assert direct_namespace["GeneratedParser"]().parse([Token("ITEM")], "start") is None


def test_unscoped_optional_group_wrap_generates_a_compilable_parser() -> None:
    generated = _generate_legacy_group_wrap(
        "<S> ::= <Seed> Child => (<A> | <B>)?\n"
        "<Seed> ::= @Seed SEED\n"
        "<A> ::= @A A\n"
        "<B> ::= @B B"
    )

    compile(generated.module_text, "<generated-legacy-group-wrap>", "exec")


@pytest.mark.parametrize(
    ("operator", "property_name"),
    (("Child =>", "Child"), ("Children +=>", "Children")),
)
def test_unscoped_required_group_wrap_preserves_each_branch_at_runtime(
    operator: str,
    property_name: str,
) -> None:
    generated = _generate_legacy_group_wrap(
        f"<S> ::= <Seed> {operator} (<A> | <B>)\n"
        "<Seed> ::= @Seed SEED\n"
        "<A> ::= @A A\n"
        "<B> ::= @B B"
    )

    for branch_token in ("A", "B"):
        namespace, node = _execute(
            generated.module_text,
            [Token("SEED", start=0, end=1), Token(branch_token, start=2, end=3)],
        )

        children = (node.Child,) if property_name == "Child" else node.Children
        assert type(node) is namespace[branch_token]
        assert tuple(type(child).__name__ for child in children) == ("Seed",)


def test_direct_captured_terminal_is_exact() -> None:
    _, parser_ir, source = _generate("<S> ::= ITEM")
    production = parser_ir.productions[0]
    captured_ir = replace(
        parser_ir,
        productions=(
            replace(
                production,
                alternatives=(replace(production.alternatives[0], result_index=0),),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, captured_ir, {"start": "S"})

    _, direct_result = _execute(direct.module_text, [Token("ITEM")])
    assert _shape(direct_result) == "ITEM"


@pytest.mark.parametrize(
    ("grammar", "tokens", "expected"),
    [
        ("<S> ::= ITEM -= JUNK", [Token("ITEM"), Token("JUNK")], None),
        (
            "<S> ::= ITEM -= <Discarded>\n<Discarded> ::= JUNK",
            [Token("ITEM"), Token("JUNK")],
            None,
        ),
        ("#Name ::= ID\n<S> ::= #Name", [Token("ID", "Name")], "Name"),
        ("<S> ::= '+'", [Token("+")], None),
        ("<S> ::= &NUMBER", [Token("NUMBER", "42", value=42)], 42),
        ("<S> ::= &NUMBER", [Token("NUMBER", "42")], "42"),
    ],
    ids=(
        "discarded-terminal",
        "discarded-nonterminal",
        "identifier",
        "lexeme",
        "constant-value",
        "constant-text-fallback",
    ),
)
def test_direct_core_terminal_operations_are_exact(
    grammar: str,
    tokens: list[Token],
    expected: object,
) -> None:
    direct, _, _ = _generate(grammar)
    _, direct_result = _execute(direct.module_text, tokens)

    assert _shape(direct_result) == expected


@pytest.mark.parametrize(
    ("constant", "expected"),
    [("Истина", True), ("Ложь", False), ("Неопределено", None), ("Kinds.Value", "Kinds.Value")],
)
def test_direct_canonical_return_constants_are_exact(
    constant: str,
    expected: object,
) -> None:
    direct, _, _ = _generate(f"<S> ::= := {constant}")
    _, direct_result = _execute(direct.module_text, [])

    assert _shape(direct_result) == expected


def test_direct_undefined_value_is_exact() -> None:
    _, parser_ir, source = _generate("<S> ::= := Неопределено")
    alternative = parser_ir.productions[0].alternatives[0]
    undefined = UndefinedValue("Неопределено", alternative.operations[0].source_span)
    undefined_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(replace(alternative, operations=(undefined,)),),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, undefined_ir, {"start": "S"})

    _, direct_result = _execute(direct.module_text, [])
    assert _shape(direct_result) is None


def test_direct_parser_reuses_iterable_input_and_checks_full_consumption() -> None:
    direct, _, _ = _generate("<S> ::= ITEM")
    namespace: dict[str, object] = {}
    exec(compile(direct.module_text, "<semantic-parser>", "exec"), namespace)
    parser = namespace["GeneratedParser"]()

    assert parser.parse(iter([Token("ITEM")]), "start") is None
    assert parser.parse([Token("ITEM")], "start") is None
    with pytest.raises(namespace["GeneratedParseError"]) as caught:
        parser.parse([Token("ITEM"), Token("ITEM")], "start")
    assert type(caught.value) is namespace["GeneratedParseError"]
    assert caught.value.position == 1
    assert caught.value.actual == "ITEM"
    assert caught.value.expected == ("$",)
    assert caught.value.args == ("unexpected 'ITEM' at token 1; expected ('$',)",)
    assert str(caught.value) == "unexpected 'ITEM' at token 1; expected ('$',)"


@pytest.mark.parametrize(
    ("grammar", "tokens", "k", "expected"),
    [
        ("<S> ::= ITEM", [Token("BAD")], 1, (0, "BAD", ("ITEM",))),
        ("<S> ::= ITEM", [], 1, (0, "$", ("ITEM",))),
        ("<S> ::= ITEM", [Token("ITEM"), Token("ITEM")], 1, (1, "ITEM", ("$",))),
        ("<S> ::= 'a' 'b' | 'a' 'c'", [Token("a"), Token("x")], 2, (1, "x", ("b", "c"))),
        ("<S> ::= 'a' 'b' | 'c'", [Token("a"), Token("x")], 1, (1, "x", ("b",))),
    ],
    ids=("bad", "eof", "trailing", "k2", "committed"),
)
def test_direct_errors_are_exact(
    grammar: str,
    tokens: list[Token],
    k: int,
    expected: tuple[int, str, tuple[str, ...]],
) -> None:
    direct, _, _ = _generate(grammar, k=k)
    namespace = _execute_without_parse(direct.module_text)
    error_type = namespace["GeneratedParseError"]
    parser = namespace["GeneratedParser"]()

    with pytest.raises(error_type) as caught:
        parser.parse(tokens, "start")
    position, actual, expected_tokens = expected
    assert type(caught.value) is error_type
    assert caught.value.args == (
        f"unexpected {actual!r} at token {position}; expected {expected_tokens!r}",
    )
    assert str(caught.value) == caught.value.args[0]
    assert (caught.value.position, caught.value.actual, caught.value.expected) == expected


PATH_FACTS_GRAMMAR = (
    "<S> ::= <Base> Child => <Choice>?\n"
    "<Base> ::= @NewBase BASE\n"
    "<Choice> ::= @NewBetween (NOT Inverted := Истина)? BETWEEN <Tail>\n"
    "<Choice> ::= @NewIn (NOT Inverted := Истина)? IN <Tail>\n"
    "<Tail> ::= VALUE"
)
SHARED_TEST_GRAMMAR = (
    "<S> ::= <U> | <V>\n"
    "<U> ::= A P X | B P X | B R\n"
    "<V> ::= A P Y | B P Y | A T"
)
NAME_OR_CALL_GRAMMAR = (
    "#Name ::= ID\n"
    "<S> ::= @Chain Parts += <Member> ('.' Parts += <Member>)*\n"
    "<Member> ::= @Reference Name = #Name | @Call Name = #Name '(' ')'"
)


@pytest.mark.parametrize(
    ("tokens", "cursor", "position", "actual", "expected", "source_offset"),
    [
        ([Token("ID", "A", 0, 1), Token("ID", "B", 2, 3)], 0, 1, "ID", ("$", "(", "."), 2),
        (
            [
                Token("ID", "Объект", 0, 6),
                Token(".", ".", 6, 7),
                Token("ID", "Поле", 7, 11),
                Token("ID", "Третье", 12, 18),
            ],
            2, 3, "ID", ("$", "(", "."), 12,
        ),
        ([Token("ID", "F", 0, 1), Token("(", "(", 1, 2)], 2, 2, "$", (")",), 2),
    ],
    ids=("A B", "member", "F( with trailing trivia"),
)
def test_name_or_call_error_points_at_unexpected_token(
    tokens, cursor, position, actual, expected, source_offset
) -> None:
    direct, _, _ = _generate(NAME_OR_CALL_GRAMMAR, k=2)
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()

    with pytest.raises(namespace["GeneratedParseError"]) as raised:
        parser.parse(tokens, "start")
    error = raised.value
    assert parser._position == cursor
    assert (error.position, error.actual, error.expected) == (position, actual, expected)
    point = tokens[error.position].start if error.position < len(tokens) else tokens[-1].end
    assert point == source_offset


@pytest.mark.parametrize(
    ("grammar", "k", "types", "cursor", "position", "actual", "expected"),
    [
        (PATH_FACTS_GRAMMAR, 2, "BASE NOT BAD", 1, 2, "BAD", ("BETWEEN", "IN")),
        (PATH_FACTS_GRAMMAR, 2, "BASE NOT", 1, 2, "$", ("BETWEEN", "IN")),
        (SHARED_TEST_GRAMMAR, 3, "A P BAD", 0, 2, "BAD", ("X", "Y")),
        (SHARED_TEST_GRAMMAR, 3, "B P", 0, 2, "$", ("X", "Y")),
        (SHARED_TEST_GRAMMAR, 3, "A BAD", 0, 1, "BAD", ("P", "T")),
        (SHARED_TEST_GRAMMAR, 3, "B BAD", 0, 1, "BAD", ("P", "R")),
    ],
    ids=("not-bad", "not-eof", "shared-bad", "shared-eof", "after-a", "after-b"),
)
def test_failed_probe_preserves_cursor_and_reports_its_own_expected_set(
    grammar, k, types, cursor, position, actual, expected
) -> None:
    direct, _, _ = _generate(grammar, k=k)
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()

    with pytest.raises(namespace["GeneratedParseError"]) as raised:
        parser.parse([Token(kind) for kind in types.split()], "start")
    error = raised.value
    assert parser._position == cursor
    assert (error.position, error.actual, error.expected) == (position, actual, expected)


def test_explicit_error_leaf_reports_the_probe_that_selected_it() -> None:
    _, parser_ir, source = _generate("<S> ::= A | A B", k=2)
    production = parser_ir.productions[0]
    decision = production.decision
    nodes = tuple(
        ImmediateError(("B",))
        if isinstance(node, CommitAlternative) and node.outcome.alternative == 1
        else node
        for node in decision.dag.nodes
    )
    decision = replace(decision, dag=replace(decision.dag, nodes=nodes))
    parser_ir = replace(parser_ir, productions=(replace(production, decision=decision),))
    direct = generate_python_semantic_parser(source, parser_ir, {"start": "S"})
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()

    with pytest.raises(namespace["GeneratedParseError"]) as raised:
        parser.parse([Token("A")], "start")
    error = raised.value
    assert parser._position == 0
    assert (error.position, error.actual, error.expected) == (1, "$", ("B",))


def test_direct_identifier_mismatch_error_is_exact() -> None:
    direct, _, _ = _generate("#Name ::= ID\n<S> ::= #Name")
    namespace = _execute_without_parse(direct.module_text)
    error_type = namespace["GeneratedParseError"]
    parser = namespace["GeneratedParser"]()

    with pytest.raises(error_type) as caught:
        parser.parse([Token("BAD")], "start")
    assert type(caught.value) is error_type
    assert caught.value.args == ("unexpected 'BAD' at token 0; expected ('ID',)",)
    assert str(caught.value) == "unexpected 'BAD' at token 0; expected ('ID',)"
    assert (caught.value.position, caught.value.actual, caught.value.expected) == (
        0,
        "BAD",
        ("ID",),
    )


def test_direct_unknown_entrypoint_error_is_exact() -> None:
    direct, _, _ = _generate("<S> ::= ITEM")
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()

    with pytest.raises(ValueError) as caught:
        parser.parse([], "missing")
    assert type(caught.value) is ValueError
    assert caught.value.args == ("unknown entrypoint 'missing'",)
    assert str(caught.value) == "unknown entrypoint 'missing'"


@pytest.mark.parametrize(("budget", "form"), [(0, "shared_dispatch"), (100, "structured")])
def test_direct_uses_the_supplied_placements_and_only_reaches_needed_tests(budget, form):
    _, parser_ir, source = _generate(SHARED_TEST_GRAMMAR, k=3)
    plan = plan_execution(parser_ir, ExecutionProfile(duplication_budget=budget))
    site = DecisionSite(IrSite("S", None, ()))
    assert plan.decisions[site].form == form
    direct = generate_python_semantic_parser(source, parser_ir, {"start": "S"}, plan=plan)
    root = direct.module_text.split("    def _p_0000(self):")[1].split("    def _p_0001(self):")[0]
    assert root.count("self._type_at(2)") == (1 if budget == 0 else 2)
    namespace = _execute_without_parse(direct.module_text)
    probes = []
    parser = _record_probes(namespace, probes)
    for text in ("A T", "B R", "A P X", "B P X", "A P Y", "B P Y"):
        probes.clear()
        tokens = [Token(kind) for kind in text.split()]
        parser.parse(tokens, "start")
        assert parser._position == len(tokens)
        assert ((0, 2) in probes) == (len(tokens) == 3)

    for text, actual in (("A P BAD", "BAD"), ("B P", "$")):
        probes.clear()
        with pytest.raises(namespace["GeneratedParseError"]) as raised:
            parser.parse([Token(kind) for kind in text.split()], "start")
        error = raised.value
        assert parser._position == 0
        assert (error.position, error.actual, error.expected) == (2, actual, ("X", "Y"))
        assert probes == [(0, 0), (0, 1), (0, 2)]


@pytest.mark.parametrize("budget", [0, 100])
def test_nested_decisions_preserve_outer_continuations(budget):
    grammar = (
        "<S> ::= ((A C | B D) | -= (<U> | <V>) END) STOP\n"
        "<U> ::= A P X | B P X | B R\n"
        "<V> ::= A P Y | B P Y | A T"
    )
    _, parser_ir, source = _generate(grammar, k=3)
    plan = plan_execution(parser_ir, ExecutionProfile(duplication_budget=budget))
    direct = generate_python_semantic_parser(source, parser_ir, {"start": "S"}, plan=plan)
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()

    for text in ("A P X END STOP", "B P Y END STOP", "A C STOP", "B D STOP", "B R END STOP"):
        tokens = [Token(kind) for kind in text.split()]
        parser.parse(tokens, "start")
        assert parser._position == len(tokens)


def test_direct_rejects_missing_sites_in_external_plan():
    _, parser_ir, source = _generate(SHARED_TEST_GRAMMAR, k=3)
    plan = replace(plan_execution(parser_ir), decisions={})
    with pytest.raises(ValueError, match="missing decision"):
        generate_python_semantic_parser(source, parser_ir, {"start": "S"}, plan=plan)


def test_direct_shared_dag_size_is_linear_in_unique_nodes() -> None:
    series: list[tuple[int, int, int]] = []
    for depth in (2, 4, 8, 16, 32):
        shared_ir = _diamonds(depth)
        dag = shared_ir.productions[0].decision.dag
        plan = plan_execution(shared_ir, ExecutionProfile(duplication_budget=0))
        module_text = generate_python_semantic_parser(
            shared_ir.source_grammar, shared_ir, {"start": "S"}, plan=plan
        ).module_text

        namespace = _execute_without_parse(module_text)
        probes = []
        parser = _record_probes(namespace, probes)
        with pytest.raises(namespace["GeneratedParseError"]) as raised:
            parser.parse([Token("A")] * (depth - 1), "start")
        assert parser._position == 0
        assert raised.value.position == depth - 1
        assert raised.value.actual == "$"
        assert probes == [(0, offset) for offset in range(depth)]
        series.append((len(dag.nodes), 2**depth, len(module_text)))

    base_nodes, _, base_size = series[0]
    assert series[-1][1] > series[-1][0]
    assert all(
        module_size <= base_size + 300 * (node_count - base_nodes)
        for node_count, _, module_size in series[1:]
    )


def _record_probes(namespace, probes):
    class RecordingParser(namespace["GeneratedParser"]):
        def _type_at(self, offset):
            probes.append((self._position, offset))
            return super()._type_at(offset)

    return RecordingParser()


@pytest.mark.parametrize(
    ("operator", "constructor", "inverted"),
    [
        ("BETWEEN", "NewBetween", None),
        ("IN", "NewIn", None),
        ("NOT BETWEEN", "NewBetween", True),
        ("NOT IN", "NewIn", True),
    ],
)
def test_direct_path_facts_run_the_selected_body_without_rechecking_tokens(
    operator, constructor, inverted
) -> None:
    direct, _, _ = _generate(PATH_FACTS_GRAMMAR, k=2)
    namespace = _execute_without_parse(direct.module_text)
    probes = []
    parser = _record_probes(namespace, probes)
    tokens = [Token(kind) for kind in f"BASE {operator} VALUE".split()]

    result = parser.parse(tokens, "start")

    assert type(result) is namespace[constructor]
    assert type(result.Child) is namespace["NewBase"]
    assert result.Inverted is inverted
    # BASE and VALUE still need ordinary validation. The decision already
    # established the operator token(s), including both parts of NOT IN.
    expected = [(0, 0), (1, 0)]
    if inverted:
        expected.append((1, 1))
    assert probes == [*expected, (len(tokens) - 1, 0)]


@pytest.mark.parametrize(
    ("token", "value"),
    [
        (Token("ID", "ident", 2, 7), "ident"),
        (Token("RAW", "raw", 2, 5), "RAW"),
        (Token("NUMBER", "003", 2, 5), "003"),
        (CountingToken(0), 0),
    ],
)
def test_known_capture_uses_one_probe_and_preserves_the_terminal_value(token, value):
    direct, _, _ = _generate(
        "#Name ::= ID\n"
        "<S> ::= <Base> Child => <Choice>?\n"
        "<Base> ::= @NewBase BASE\n"
        "<Choice> ::= @Num Value = &NUMBER | @Name Value = #Name | @Raw Value = RAW"
    )
    namespace = _execute_without_parse(direct.module_text)
    probes = []
    parser = _record_probes(namespace, probes)

    result = parser.parse([Token("BASE"), token], "start")

    assert result.Value == value
    assert result.span == namespace["SourceSpan"](token.start, token.end)
    assert probes == [(0, 0), (1, 0)]
    if isinstance(token, CountingToken):
        assert token.value_reads == 1


def test_failed_specialized_decision_does_not_repeat_probes_or_undo_prior_effects():
    direct, _, _ = _generate(PATH_FACTS_GRAMMAR, k=2)
    namespace = _execute_without_parse(direct.module_text)
    probes = []
    parser = _record_probes(namespace, probes)
    base = namespace["NewBase"]
    effects = []

    def construct_base(span):
        effects.append(("base", span))
        return base(span)

    namespace["NewBase"] = construct_base
    with pytest.raises(namespace["GeneratedParseError"]) as raised:
        parser.parse([Token("BASE", start=1, end=5), Token("NOT"), Token("BAD")], "start")

    assert effects == [("base", namespace["SourceSpan"](1, 5))]
    assert parser._position == 1
    assert raised.value.actual == "BAD"
    assert probes == [(0, 0), (1, 0), (1, 1)]


@pytest.mark.parametrize(("k", "depth"), [(2, 49), (3, 33)])
@pytest.mark.parametrize("other", ["", " | Z"])
def test_nested_choices_do_not_stack_each_probe_as_another_python_block(k, depth, other):
    prefix = "A " * (k - 1)
    grammar = (
        "<S> ::= " + ("(" + prefix + "X ") * depth + "END"
        + (" | " + prefix + "Y" + other + ")") * depth
    )
    direct, _, _ = _generate(grammar, k=k)
    tokens = ([Token("A")] * (k - 1) + [Token("X")]) * depth
    _execute(direct.module_text, [*tokens, Token("END")])
    if other:
        _execute(direct.module_text, [*tokens[:-k], Token("Z")])


def test_recursive_optional_wrapper_adds_its_field_to_the_returned_seed():
    direct, _, _ = _generate("<S> ::= <Leaf> Child => <S>?\n<Leaf> ::= @Leaf ITEM")
    namespace, root = _execute(direct.module_text, [Token("ITEM"), Token("ITEM")])
    assert type(root.Child) is namespace["Leaf"]
    assert root.Child.Child is None


def test_optional_wrapper_returns_both_its_seed_and_its_wrapped_branch():
    direct, _, _ = _generate(
        "<S> ::= <Leaf> Child => <Rest>?\n<Rest> ::= <Leaf> Other => <Wrap>?\n"
        "<Leaf> ::= @Leaf ITEM\n<Wrap> ::= @Wrap C"
    )
    items = [Token("ITEM"), Token("ITEM")]
    namespace, seed = _execute(direct.module_text, items)
    assert type(seed.Child) is namespace["Leaf"]
    namespace, wrapped = _execute(direct.module_text, [*items, Token("C")])
    assert type(wrapped.Child) is type(wrapped.Other) is namespace["Leaf"]


def test_long_common_prefix_compiles_and_reports_the_first_failed_probe():
    prefix = 98
    grammar = (
        "<S> ::= " + "Q " * prefix + "<U> | " + "Q " * prefix + "<V>\n"
        "<U> ::= A P X | B P X | B R\n<V> ::= A P Y | B P Y | A T"
    )
    direct, _, _ = _generate(grammar, k=prefix + 3)
    tokens = [Token("Q")] * prefix
    namespace, _ = _execute(direct.module_text, [*tokens, Token("A"), Token("P"), Token("X")])
    parser = namespace["GeneratedParser"]()
    with pytest.raises(namespace["GeneratedParseError"]) as error:
        parser.parse([*tokens[:-1], Token("BAD")], "start")
    assert error.value.position == prefix - 1
    assert error.value.expected == ("Q",)
    assert parser._position == 0


def test_nested_inlining_keeps_the_original_specialized_choice():
    direct, _, _ = _generate(
        "#AB ::= A | B | C\n<S> ::= <Base> Child => <Choice>?\n"
        "<Base> ::= @Base BASE\n<Choice> ::= @Target Type = #AB X | <Other>\n"
        "<Other> ::= @One A Y | @Two B Y",
        k=2,
    )
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    for suffix, name in [
        ("AX", "Target"), ("BX", "Target"), ("CX", "Target"), ("AY", "One"), ("BY", "Two")
    ]:
        result = parser.parse([Token(t, t) for t in ("BASE", *suffix)], "start")
        assert type(result) is namespace[name]
        assert type(result.Child) is namespace["Base"]
        if name == "Target":
            assert result.Type == suffix[0]
    with pytest.raises(namespace["GeneratedParseError"]) as error:
        parser.parse([Token("BASE"), Token("C"), Token("Y")], "start")
    assert (error.value.position, error.value.expected) == (2, ("X",))


@pytest.mark.parametrize("other_paths", [62, 63])
@pytest.mark.parametrize(("binding", "reads"), [("", 1), ("-= ", 0)])
def test_token_value_reads_do_not_depend_on_path_budget(other_paths, binding, reads):
    # NUMBER and EOF make the total 64 or 65, at or just beyond the limit.
    direct, _, _ = _generate(
        "<S> ::= <Base> Child => <Choice>?\n<Base> ::= @Base BASE\n"
        f"<Choice> ::= @Opt {binding}&NUMBER X | "
        + " | ".join(f"@Other{i} A{i}" for i in range(other_paths))
    )
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    for suffix in ("X", "BAD"):
        number = CountingToken(15)
        tokens = [Token("BASE"), number, Token(suffix)]
        if suffix == "X":
            parser.parse(tokens, "start")
        else:
            with pytest.raises(namespace["GeneratedParseError"]):
                parser.parse(tokens, "start")
        assert number.value_reads == reads


def test_unproven_known_consume_is_rejected_before_rendering():
    _, parser_ir, source = _generate("<S> ::= ITEM")
    production = parser_ir.productions[0]
    alternative = production.alternatives[0]
    symbol = alternative.operations[0]
    known = ConsumeKnownSymbol(symbol.symbol, True, ("ITEM",), symbol.source_span)
    production = replace(production, alternatives=(replace(alternative, operations=(known,)),))
    parser_ir = replace(parser_ir, productions=(production,))
    with pytest.raises(ValueError):
        generate_python_semantic_parser(source, parser_ir, {"start": "S"})


def test_known_consume_never_advances_past_eof():
    direct, _, _ = _generate("<S> ::= ITEM?")
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    parser.parse([], "start")

    with pytest.raises(namespace["GeneratedParseError"]) as raised:
        parser._consume_known(("ITEM",), True)

    assert parser._position == 0
    assert (raised.value.position, raised.value.actual, raised.value.expected) == (0, "$", ("ITEM",))


def test_direct_parser_supports_multiple_entrypoints() -> None:
    direct, _, _ = _generate(
        "<S> ::= ITEM\n<A> ::= OTHER",
        entrypoints={"start": "S", "other": "A"},
    )
    namespace, direct_result = _execute(direct.module_text, [Token("OTHER")], "other")

    assert _shape(direct_result) is None
    assert namespace["GeneratedParser"]().parse([Token("ITEM")], "start") is None


def test_direct_constructor_bindings_are_complete_and_field_ordered() -> None:
    direct, _, _ = _generate(
        "#Name ::= ID\n"
        "<S> ::= @Node Title = #Name Items += ITEM Joined ~= #Name "
        "Count ++= MARK Enabled := Истина Values *= <Values>\n"
        "<Values> ::= @Values += ITEM += ITEM"
    )
    tokens = [
        Token("ID", "Title", 0, 5),
        Token("ITEM", start=6, end=10),
        Token("ID", "Tail", 11, 15),
        Token("MARK", start=16, end=17),
        Token("ITEM", start=18, end=22),
        Token("ITEM", start=23, end=27),
    ]

    direct_namespace, direct_result = _execute(direct.module_text, tokens)

    assert type(direct_result) is direct_namespace["Node"]
    assert tuple(field.name for field in fields(direct_result)) == (
        "Title",
        "Items",
        "Joined",
        "Count",
        "Enabled",
        "Values",
        "span",
    )
    assert (
        direct_result.Title,
        direct_result.Items,
        direct_result.Joined,
        direct_result.Count,
        direct_result.Enabled,
        direct_result.Values,
        direct_result.span,
    ) == (
        "Title",
        ("ITEM",),
        "Tail",
        1,
        True,
        ("ITEM", "ITEM"),
        direct_namespace["SourceSpan"](0, 27),
    )
    assert direct_result.span == direct_namespace["SourceSpan"](0, 27)
    assert direct_result.Values == ("ITEM", "ITEM")
    assert "builder.values" not in direct.module_text
    assert "_Builder" not in direct.module_text
    assert "AST_CLASSES[" not in direct.module_text
    assert "NODE_DEFAULTS[" not in direct.module_text

    direct_namespace["AST_CLASSES"] = {}
    direct_namespace["NODE_DEFAULTS"] = {}
    result_with_mutated_reflection = direct_namespace["GeneratedParser"]().parse(
        tokens,
        "start",
    )
    assert _shape(result_with_mutated_reflection) == _shape(direct_result)


def test_direct_bindings_in_nested_region_are_complete() -> None:
    _, parser_ir, source = _generate("<S> ::= @Node Title = ITEM")
    alternative = parser_ir.productions[0].alternatives[0]
    construct, binding = alternative.operations
    nested_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(
                    replace(
                        alternative,
                        operations=(
                            construct,
                            ResolvedRegion((binding,), None, binding.source_span),
                        ),
                    ),
                ),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, nested_ir, {"start": "S"})

    direct_namespace, direct_result = _execute(
        direct.module_text,
        [Token("ITEM", start=3, end=7)],
    )

    assert type(direct_result) is direct_namespace["Node"]
    assert tuple(field.name for field in fields(direct_result)) == ("Title", "span")
    assert (direct_result.Title, direct_result.span) == (
        "ITEM",
        direct_namespace["SourceSpan"](3, 7),
    )


@pytest.mark.parametrize("inner_name", ["Node", "Inner"])
def test_direct_nested_region_constructor_preserves_outer_bindings(inner_name: str) -> None:
    _, parser_ir, source = _generate("<S> ::= @Node First = FIRST Last = LAST")
    alternative = parser_ir.productions[0].alternatives[0]
    construct, outer_binding, last = alternative.operations
    inner = replace(construct, constructor=inner_name)
    inner_binding = replace(
        outer_binding,
        value=replace(
            outer_binding.value,
            symbol=replace(outer_binding.value.symbol, token_type="SECOND"),
        ),
    )
    nested_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(
                    replace(
                        alternative,
                        operations=(
                            construct,
                            outer_binding,
                            ResolvedRegion(
                                (inner, inner_binding),
                                None,
                                inner_binding.source_span,
                            ),
                            last,
                        ),
                    ),
                ),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, nested_ir, {"start": "S"})

    namespace = _execute_without_parse(direct.module_text)
    calls = []
    for name in {"Node", inner_name}:
        _record_constructor_calls(namespace, name, calls)
    direct_result = namespace["GeneratedParser"]().parse(
        [Token("FIRST", end=1), Token("SECOND", start=2, end=3), Token("LAST", start=4, end=5)],
        "start",
    )

    assert direct_result.First == "FIRST"
    assert direct_result.Last == "LAST"
    assert calls == [(inner_name, (2, 3)), ("Node", (0, 5))]


def test_bsl_nested_constructor_has_its_own_binding_target() -> None:
    _, ir, source = _generate("<S> ::= @Outer First = FIRST Last = LAST")
    production, = ir.productions
    alternative, = production.alternatives
    node, first, last = alternative.operations
    inner = replace(node, constructor="Inner")
    region = ResolvedRegion((inner, first), None, first.source_span)
    alternative = replace(alternative, operations=(node, region, last))
    ir = replace(ir, productions=(replace(production, alternatives=(alternative,)),))
    text = generate_canonical_parser(source, ir, {"start": "S"}).module_text
    assert "ЭтотУзел = ЭлементыМоделиЗапроса.Outer(" in text
    inner_var = next(
        line.strip().split(" = ")[0] for line in text.splitlines()
        if " = ЭлементыМоделиЗапроса.Inner(" in line
    )
    assert inner_var != "ЭтотУзел"
    assert f"{inner_var}.First = " in text
    assert "ЭтотУзел.Last = " in text
    assert "РезультатПродукции = ЭтотУзел;" in text


def test_replaced_direct_constructor_runs_once_before_its_successor() -> None:
    _, ir, source = _generate("<S> ::= @First A B")
    production, = ir.productions
    alternative, = production.alternatives
    node, first, last = alternative.operations
    alternative = replace(
        alternative, operations=(node, first, replace(node, constructor="Last"), last),
    )
    ir = replace(ir, productions=(replace(production, alternatives=(alternative,)),))
    generated = generate_python_semantic_parser(source, ir, {"start": "S"})
    namespace = _execute_without_parse(generated.module_text)
    calls = []
    for name in ("First", "Last"):
        _record_constructor_calls(namespace, name, calls)
    result = namespace["GeneratedParser"]().parse([Token("A", end=1), Token("B", start=2, end=3)], "start")
    assert type(result).__name__ == "Last"
    assert calls == [("First", (0, 1)), ("Last", (0, 3))]


@pytest.mark.parametrize("recursive_inner", [True, False])
def test_recursive_region_does_not_mix_local_and_outer_builders(recursive_inner: bool) -> None:
    _, ir, source = _generate("<S> ::= @Outer A Child = <S> | @End STOP")
    production, = ir.productions
    first, second = production.alternatives
    node, token, call = first.operations
    inner = replace(node, constructor="Inner")
    if recursive_inner:
        operations = (node, token, ResolvedRegion((inner, call), None, first.source_span))
    else:
        binding = replace(call, property="Inside", value=token)
        operations = (node, ResolvedRegion((inner, binding), None, first.source_span), call)
    production = replace(production, alternatives=(replace(first, operations=operations), second))
    ir = replace(ir, productions=(production,))
    generated = generate_python_semantic_parser(source, ir, {"start": "S"})
    namespace, result = _execute(generated.module_text, [Token("A"), Token("STOP")])
    assert type(result) is namespace["Outer"]
    if not recursive_inner:
        assert type(result.Child) is namespace["End"]
    bsl = generate_canonical_parser(source, ir, {"start": "S"}).module_text
    assert "СтекПродолжений" not in bsl
    assert "ЭтотУзел.Inside" not in bsl


def test_recursive_wrapper_preserves_outer_constructor_across_its_seed() -> None:
    from parsergen.parser_ir import ConstructNode

    _, ir, source = _generate("<S> ::= <Leaf> Next => <S> | @End STOP\n<Leaf> ::= @Leaf ITEM")
    production, leaf = ir.productions
    first, second = production.alternatives
    wrapper, = first.operations
    span = first.source_span
    seed = ResolvedRegion((ConstructNode("Inner", span), wrapper.seed), 1, span)
    first = replace(
        first, operations=(ConstructNode("Outer", span), replace(wrapper, seed=seed)), result_index=1,
    )
    ir = replace(ir, productions=(replace(production, alternatives=(first, second)), leaf))

    bsl = generate_canonical_parser(source, ir, {"start": "S"}).module_text
    assert "СтекПродолжений" not in bsl
    assert "ЭтотУзел = ЭлементыМоделиЗапроса.Inner(" not in bsl
    generated = generate_python_semantic_parser(source, ir, {"start": "S"})
    namespace, result = _execute(generated.module_text, [Token("ITEM"), Token("STOP")])
    assert type(result) is namespace["Outer"]


def test_direct_constructor_locals_are_unique_across_constructor_field_pairs() -> None:
    _, parser_ir, source = _generate(
        "<S> ::= @A_B C = FIRST -= <Inner>\n<Inner> ::= @A B_C = SECOND"
    )
    outer_alternative = parser_ir.productions[0].alternatives[0]
    inner_alternative = parser_ir.productions[1].alternatives[0]
    outer_construct, outer_binding, _ = outer_alternative.operations
    inner_construct, inner_binding = inner_alternative.operations
    nested_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(
                    replace(
                        outer_alternative,
                        operations=(
                            outer_construct,
                            outer_binding,
                            ResolvedRegion(
                                (inner_construct, inner_binding),
                                None,
                                inner_binding.source_span,
                            ),
                        ),
                    ),
                ),
            ),
            parser_ir.productions[1],
        ),
    )
    direct = generate_python_semantic_parser(source, nested_ir, {"start": "S"})

    _, direct_result = _execute(direct.module_text, [Token("FIRST"), Token("SECOND")])

    assert direct_result.C == "FIRST"


@pytest.mark.parametrize(
    ("grammar", "tokens", "expected"),
    [
        ("<S> ::= (A | B)", [Token("B")], None),
        ("<S> ::= @Node Item = (A | B)", [Token("B")], "B"),
    ],
    ids=("two-way-dispatch", "value-dispatch-nested-branch-result"),
)
def test_direct_dispatches_are_exact(
    grammar: str,
    tokens: list[Token],
    expected: object,
) -> None:
    direct, _, _ = _generate(grammar)

    _, direct_result = _execute(direct.module_text, tokens)

    if expected is None:
        assert direct_result is None
    else:
        assert direct_result.Item == expected


@pytest.mark.parametrize(
    ("tokens", "expected"),
    (([Token("A")], "A"), ([], None)),
    ids=("present", "exit"),
)
def test_direct_optional_branch_and_exit_operations_are_exact(
    tokens: list[Token],
    expected: str | None,
) -> None:
    grammar = "<S> ::= @Node Item = (A | B)?"
    direct, _, _ = _generate(grammar)

    _, direct_result = _execute(direct.module_text, tokens)

    assert direct_result.Item == expected


def test_direct_optional_exit_operations_preserve_order() -> None:
    _, parser_ir, source = _generate("<S> ::= @Node Flag := Ложь Item = A?")
    alternative = parser_ir.productions[0].alternatives[0]
    optional = alternative.operations[2]
    assert isinstance(optional, OptionalBranch)
    exit_operations = (
        AssignConstant("Flag", "Истина", optional.source_span),
        AssignConstant("Flag", "Ложь", optional.source_span),
    )
    specialized_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(
                    replace(
                        alternative,
                        operations=(
                            alternative.operations[0],
                            alternative.operations[1],
                            replace(optional, exit_operations=exit_operations),
                        ),
                    ),
                ),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, specialized_ir, {"start": "S"})

    _, direct_result = _execute(direct.module_text, [])

    assert direct_result.Flag is False


def test_direct_parse_branch_value_uses_its_nested_result_index() -> None:
    _, parser_ir, source = _generate("<S> ::= @Node Item = (A | B)")
    alternative = parser_ir.productions[0].alternatives[0]
    binding = alternative.operations[1]
    dispatch = binding.value
    branch_value = dispatch.branches[0].value
    first = branch_value.operations[0]
    second = replace(first, symbol=replace(first.symbol, token_type="C"))
    specialized_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(
                    replace(
                        alternative,
                        operations=(
                            alternative.operations[0],
                            replace(
                                binding,
                                value=replace(
                                    dispatch,
                                    branches=(
                                        replace(
                                            dispatch.branches[0],
                                            value=replace(
                                                branch_value,
                                                operations=(first, second),
                                                result_index=1,
                                            ),
                                        ),
                                        dispatch.branches[1],
                                    ),
                                ),
                            ),
                        ),
                    ),
                ),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, specialized_ir, {"start": "S"})

    _, direct_result = _execute(direct.module_text, [Token("A"), Token("C")])

    assert direct_result.Item == "C"


@pytest.mark.parametrize(
    "values",
    ([], [1]),
    ids=("empty", "one"),
)
def test_direct_repeat_is_exact(values: list[int]) -> None:
    grammar = "<S> ::= @Node Items += &NUMBER*"
    direct, _, _ = _generate(grammar)
    tokens = [Token("NUMBER", str(value), value=value) for value in values]

    _, direct_result = _execute(direct.module_text, tokens)

    assert direct_result.Items == tuple(values)


def test_direct_repeat_captures_each_counting_token_once() -> None:
    grammar = "<S> ::= @Node Items += &NUMBER*"
    direct, _, _ = _generate(grammar)
    direct_token = CountingToken(42)

    _, direct_result = _execute(direct.module_text, [direct_token])

    assert direct_token.value_reads == 1


def test_direct_repeat_handles_5000_items_and_parser_reuse() -> None:
    direct, _, _ = _generate("<S> ::= @Node Items += &NUMBER*")
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    tokens = [Token("NUMBER", str(index), value=index) for index in range(5_000)]

    result = parser.parse(tokens, "start")
    reused_result = parser.parse([Token("NUMBER", "9", value=9)], "start")

    assert result.Items == tuple(range(5_000))
    assert reused_result.Items == (9,)


def test_direct_repeat_rejects_a_nonadvancing_malformed_ir_branch() -> None:
    _, parser_ir, source = _generate("<S> ::= A*")
    alternative = parser_ir.productions[0].alternatives[0]
    repeat = alternative.operations[0]
    assert isinstance(repeat, RepeatLoop)
    nonadvancing = replace(
        repeat,
        branches=(
            replace(
                repeat.branches[0],
                operations=(UndefinedValue("Неопределено", repeat.source_span),),
            ),
        ),
    )
    malformed_ir = replace(
        parser_ir,
        productions=(
            replace(
                parser_ir.productions[0],
                alternatives=(replace(alternative, operations=(nonadvancing,)),),
            ),
        ),
    )
    direct = generate_python_semantic_parser(source, malformed_ir, {"start": "S"})
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()

    with pytest.raises(RuntimeError, match="^repeat branch did not advance parser cursor$"):
        parser.parse([ProgressProbeToken()], "start")


def test_direct_safe_tail_recursion_parses_5000_items_without_recursive_call() -> None:
    direct, parser_ir, _ = _generate(
        "<S> ::= ITEM <Tail>\n<Tail> ::= ITEM <Tail> | ПУСТО"
    )
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    tail_production = next(item for item in parser_ir.productions if item.name == "Tail")
    tail_method = f"_p_{parser_ir.productions.index(tail_production):04d}"
    generated_tail = direct.module_text.split(f"    def {tail_method}(self):", 1)[1]
    original_limit = sys.getrecursionlimit()

    assert parser.parse([Token("ITEM") for _ in range(5_000)], "start") is None
    assert sys.getrecursionlimit() == original_limit
    assert f"self.{tail_method}()" not in generated_tail


# Mutation caught: direct Python accepts recursive call state it cannot execute.
@pytest.mark.parametrize("body", [
    "ITEM <S>(Context.Next()) | STOP",
    "@Link Value = ITEM Rest = <S>(Context.Next()) | @End STOP",
])
def test_recursive_arguments_are_rejected_by_python_target(body: str) -> None:
    with pytest.raises(
        ValueError,
        match="^Python target does not support production parameters or nonterminal call arguments$",
    ):
        _generate(f"<S>(Context) ::= {body}")


def test_direct_constructor_recursion_is_not_rendered_as_a_tail_loop() -> None:
    direct, parser_ir, _ = _generate(
        "<S> ::= @Node Value = ITEM <S> | @End STOP"
    )
    analysis = plan_execution(parser_ir)
    method = "_p_0000"
    generated_production = direct.module_text.split(f"    def {method}(self):", 1)[1]

    assert analysis.recursion_plan.sites[0].kind == "local_continuation"
    assert "continuations = []" in generated_production
    assert "def finish_site_0(saved, result):" in generated_production
    assert f"self.{method}()" not in generated_production


def test_value_carrying_right_recursion_builds_5000_linked_nodes() -> None:
    direct, _, _ = _generate(
        "<S> ::= @Link Value = ITEM Rest = <S> | @End STOP"
    )
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()
    tokens = [Token("ITEM", start=index, end=index + 1) for index in range(5_000)]
    tokens.append(Token("STOP", start=5_000, end=5_001))

    node = parser.parse(tokens, "start")

    count = 0
    while type(node).__name__ == "Link":
        assert node.span.start == count
        count += 1
        node = node.Rest
    assert count == 5_000
    assert type(node).__name__ == "End"


def test_direct_local_continuation_does_not_leak_alternative_defaults() -> None:
    direct, _, _ = _generate("<S> ::= @Link X = A Rest = <S> | @Link Y = B")

    namespace, result = _execute(
        direct.module_text,
        [Token("A"), Token("B")],
    )

    assert type(result) is namespace["Link"]
    assert (result.X, result.Y) == ("A", None)
    assert type(result.Rest) is namespace["Link"]
    assert (result.Rest.X, result.Rest.Y) == (None, "B")


def test_direct_discarded_self_call_returns_none_instead_of_base_result() -> None:
    direct, _, _ = _generate("<S> ::= 'a' -= <S> | @End STOP")

    _, result = _execute(
        direct.module_text,
        [Token("a"), Token("STOP")],
    )

    assert result is None


def test_direct_right_recursion_with_constant_suffix_is_iterative() -> None:
    direct, _, _ = _generate(
        "<S> ::= @Link Value = ITEM Rest = <S> Kind := Истина | @End STOP"
    )
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    tokens = [
        Token("ITEM", text=str(index), start=index, end=index + 1)
        for index in range(1_500)
    ]
    tokens.append(Token("STOP", start=1_500, end=1_501))
    original_limit = sys.getrecursionlimit()

    node = parser.parse(tokens, "start")

    values = []
    starts = []
    while type(node) is namespace["Link"]:
        assert node.Kind is True
        values.append(node.Value)
        starts.append(node.span.start)
        node = node.Rest
    assert sys.getrecursionlimit() == original_limit
    assert values == ["ITEM"] * 1_500
    assert starts == list(range(1_500))
    assert type(node) is namespace["End"]


@pytest.mark.parametrize(
    ("grammar", "item_tokens", "item_width", "property_name"),
    (
        (
            "<S> ::= @ModuleElements (METHOD Item = ITEM Rest = <S>)?",
            ("METHOD", "ITEM"),
            2,
            "Item",
        ),
        (
            "<S> ::= @CodeBlock (First = ITEM (SEMICOLON Rest = <S>)?)?",
            ("ITEM", "SEMICOLON"),
            2,
            "First",
        ),
    ),
    ids=("module-elements-outer-optional", "code-block-nested-optional"),
)
def test_bsl_shaped_optional_recursion_builds_1500_linked_nodes_iteratively(
    grammar: str,
    item_tokens: tuple[str, ...],
    item_width: int,
    property_name: str,
) -> None:
    direct, parser_ir, _ = _generate(grammar)
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()
    token_types = item_tokens * 1_500
    tokens = [
        Token(token_type, start=index, end=index + 1)
        for index, token_type in enumerate(token_types)
    ]
    original_limit = sys.getrecursionlimit()

    node = parser.parse(tokens, "start")

    assert sys.getrecursionlimit() == original_limit
    assert "self._p_0000()" not in direct.module_text.split(
        "    def _p_0000(self):", 1
    )[1]
    assert len(plan_execution(parser_ir).recursion_plan.sites) == 1
    for index in range(1_500):
        assert getattr(node, property_name) == "ITEM"
        assert node.span.start == index * item_width
        assert node.span.end == len(tokens)
        node = node.Rest
    assert getattr(node, property_name) is None
    assert node.Rest is None
    assert node.span.start == len(tokens)
    assert node.span.end == len(tokens)


def _record_constructor_calls(
    namespace: dict[str, object],
    name: str,
    calls: list[tuple[str, tuple[int, int]]],
    *,
    fail_on: int | None = None,
) -> None:
    original = namespace[name]

    def factory(*values: object) -> object:
        span = values[-1]
        calls.append((name, (span.start, span.end)))
        if fail_on is not None and len(calls) == fail_on:
            raise RuntimeError("injected freeze failure")
        return original(*values)

    namespace[name] = factory


def test_value_carrying_right_recursion_preserves_freeze_and_span_order() -> None:
    direct, _, _ = _generate(
        "<S> ::= @Link Value = ITEM Rest = <S> | @End STOP"
    )
    tokens = [Token("ITEM", start=index, end=index + 1) for index in range(3)]
    tokens.append(Token("STOP", start=3, end=4))
    direct_namespace = _execute_without_parse(direct.module_text)
    direct_calls: list[tuple[str, tuple[int, int]]] = []
    _record_constructor_calls(direct_namespace, "Link", direct_calls)
    _record_constructor_calls(direct_namespace, "End", direct_calls)

    direct_namespace["GeneratedParser"]().parse(tokens, "start")

    assert direct_calls == [
        ("End", (3, 4)),
        ("Link", (2, 4)),
        ("Link", (1, 4)),
        ("Link", (0, 4)),
    ]


def test_value_carrying_right_recursion_raises_on_the_same_freeze_node() -> None:
    direct, _, _ = _generate(
        "<S> ::= @Link Value = ITEM Rest = <S> | @End STOP"
    )
    tokens = [Token("ITEM", start=index, end=index + 1) for index in range(3)]
    tokens.append(Token("STOP", start=3, end=4))
    direct_namespace = _execute_without_parse(direct.module_text)
    direct_calls: list[tuple[str, tuple[int, int]]] = []
    _record_constructor_calls(direct_namespace, "Link", direct_calls, fail_on=3)
    _record_constructor_calls(direct_namespace, "End", direct_calls, fail_on=3)

    with pytest.raises(RuntimeError, match="^injected freeze failure$"):
        direct_namespace["GeneratedParser"]().parse(tokens, "start")

    assert direct_calls == [
        ("End", (3, 4)),
        ("Link", (2, 4)),
        ("Link", (1, 4)),
    ]


def test_multiple_local_continuation_sites_unwind_lifo_without_single_site_tag_stack() -> None:
    single_site, _, _ = _generate(
        "<S> ::= @Link Value = ITEM Rest = <S> | @End STOP"
    )
    direct, _, _ = _generate(
        "<S> ::= @ItemA Value = A Rest = <S> | "
        "@ItemB Value = B Rest = <S> | @End STOP"
    )
    tokens = [
        Token("A", start=0, end=1),
        Token("B", start=1, end=2),
        Token("A", start=2, end=3),
        Token("STOP", start=3, end=4),
    ]

    _, direct_result = _execute(direct.module_text, tokens)

    assert [
        type(item).__name__
        for item in (
            direct_result,
            direct_result.Rest,
            direct_result.Rest.Rest,
            direct_result.Rest.Rest.Rest,
        )
    ] == ["ItemA", "ItemB", "ItemA", "End"]
    assert "continuation_sites = []" in direct.module_text
    assert "continuation_sites = []" not in single_site.module_text


def test_wrap_value_local_continuation_saves_its_seed_before_recursing() -> None:
    grammar = "<S> ::= <Leaf> Next => <S> | @End STOP\n<Leaf> ::= @Leaf ITEM"
    direct, _, _ = _generate(grammar)
    tokens = [Token("ITEM", start=0, end=4), Token("STOP", start=5, end=9)]

    direct_namespace, direct_result = _execute(direct.module_text, tokens)

    assert type(direct_result) is direct_namespace["End"]
    assert tuple(field.name for field in fields(direct_result)) == ("Next", "span")
    assert type(direct_result.Next) is direct_namespace["Leaf"]
    assert tuple(field.name for field in fields(direct_result.Next)) == ("span",)
    assert (direct_result.Next.span, direct_result.span) == (
        direct_namespace["SourceSpan"](0, 4),
        direct_namespace["SourceSpan"](5, 9),
    )


# Mutation caught: discard the live completed wrapper or overwrite its seed
# with the nested recursive result while unwinding multiple frames.
def test_completed_prefix_wrap_survives_discarded_recursive_results() -> None:
    direct, _, _ = _generate(
        "<S> ::= <Leaf> Next => <Wrapped> -= <S> | @End STOP\n"
        "<Leaf> ::= @Leaf ITEM\n<Wrapped> ::= @Wrapped WRAP"
    )
    namespace, result = _execute(direct.module_text, [
        Token("ITEM", start=0, end=1), Token("WRAP", start=2, end=3),
        Token("ITEM", start=4, end=5), Token("WRAP", start=6, end=7),
        Token("STOP", start=8, end=9),
    ])

    assert type(result) is namespace["Wrapped"]
    assert type(result.Next) is namespace["Leaf"]
    assert result.Next.span == namespace["SourceSpan"](0, 1)
    assert result.span == namespace["SourceSpan"](2, 3)
    production = direct.module_text.split("    def _p_0000(self):", 1)[1].split(
        "    def _p_0001(self):", 1
    )[0]
    assert "continuations = []" in production
    assert "self._p_0000()" not in production


def test_prepend_wrap_value_local_continuation_preserves_items_and_seed() -> None:
    grammar = "<S> ::= <Leaf> Items +=> <S> | @End STOP\n<Leaf> ::= @Leaf ITEM"
    direct, _, _ = _generate(grammar)
    tokens = [Token("ITEM", start=0, end=4), Token("STOP", start=5, end=9)]

    namespace, direct_result = _execute(direct.module_text, tokens)

    assert type(direct_result) is namespace["End"]
    assert tuple(field.name for field in fields(direct_result)) == ("Items", "span")
    assert len(direct_result.Items) == 1
    assert type(direct_result.Items[0]) is namespace["Leaf"]
    assert direct_result.Items[0].span == namespace["SourceSpan"](0, 4)
    assert direct_result.span == namespace["SourceSpan"](5, 9)


def test_direct_tail_transform_matches_the_exact_safe_analysis_site() -> None:
    direct, parser_ir, _ = _generate(
        "<S> ::= ITEM <S> | @Node Value = MARK <S> | @End STOP"
    )
    analysis = plan_execution(parser_ir)
    generated_production = direct.module_text.split("    def _p_0000(self):", 1)[1]

    assert {
        (call.site.alternative, call.kind)
        for call in analysis.recursion_plan.sites
    } == {
        (0, "tail_loop"),
        (1, "local_continuation"),
    }
    assert "        while True:" in generated_production
    assert "continuations = []" in generated_production
    assert "self._p_0000()" not in generated_production


@pytest.mark.parametrize(
    ("grammar", "tokens", "property_name", "expected", "slot"),
    (
        (
            "<S> ::= @Node A Kind := Истина Rest = <S> | @Node B Kind := Ложь Rest = <S> | @End STOP",
            [Token("A"), Token("B"), Token("STOP")],
            "Kind",
            (True, False),
            ContinuationSlot("builder_field", 2),
        ),
        (
            "<S> ::= @Node ITEM (FLAG Flag := Истина)? Rest = <S> | @End STOP",
            [Token("ITEM"), Token("FLAG"), Token("ITEM"), Token("STOP")],
            "Flag",
            (True, None),
            ContinuationSlot("builder_field", None, "Flag"),
        ),
        (
            "<S> ::= @Node Items += ITEM* END Rest = <S> | @End STOP",
            [Token("ITEM"), Token("ITEM"), Token("END"), Token("ITEM"), Token("END"), Token("STOP")],
            "Items",
            (("ITEM", "ITEM"), ("ITEM",)),
            ContinuationSlot("builder_field", None, "Items"),
        ),
    ),
    ids=("constant-before-recursion", "optional-builder-field", "repeat-builder-field"),
)
def test_direct_local_continuation_preserves_builder_fields_changed_by_control(
    grammar: str,
    tokens: list[Token],
    property_name: str,
    expected: tuple[object, object],
    slot: ContinuationSlot,
) -> None:
    direct, parser_ir, _ = _generate(grammar)

    _, result = _execute(direct.module_text, tokens)

    assert (getattr(result, property_name), getattr(result.Rest, property_name)) == expected
    assert all(
        call.layout is not None and slot in call.layout.slots
        for call in plan_execution(parser_ir).recursion_plan.sites
    )


@pytest.mark.parametrize(
    "grammar",
    (
        "<S> ::= (ITEM <S>) | ПУСТО",
        "<S> ::= (ITEM -= <S> | STOP) | ПУСТО",
    ),
    ids=("resolved-region", "dispatch"),
)
def test_direct_safe_tail_recursion_inside_final_control_region_is_iterative(
    grammar: str,
) -> None:
    direct, parser_ir, _ = _generate(grammar)
    analysis = plan_execution(parser_ir)
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()
    original_limit = sys.getrecursionlimit()

    assert parser.parse([Token("ITEM") for _ in range(5_000)], "start") is None
    assert sys.getrecursionlimit() == original_limit
    assert len(analysis.recursion_plan.sites) == 1
    assert analysis.recursion_plan.sites[0].kind == "tail_loop"


@pytest.mark.parametrize(
    ("grammar", "tokens"),
    (
        (
            "<S> ::= := Истина ITEM -= (<S>) | STOP",
            [Token("ITEM"), Token("ITEM"), Token("STOP")],
        ),
    ),
    ids=("dispatch",),
)
def test_direct_nested_tail_does_not_discard_a_live_enclosing_result(
    grammar: str,
    tokens: list[Token],
) -> None:
    direct, parser_ir, _ = _generate(grammar)
    analysis = plan_execution(parser_ir)
    outer = next(
        item
        for item in analysis.recursion_plan.sequence_liveness
        if item.site == IrSite("S", 0, ())
    )

    _, result = _execute(direct.module_text, tokens)

    assert outer.live_after == tuple(frozenset({0}) for _ in outer.live_after)
    assert analysis.recursion_plan.sites == ()
    assert result is True


def test_direct_nested_resolved_region_does_not_discard_a_live_enclosing_result() -> None:
    direct, parser_ir, source = _generate("<S> ::= := Истина ITEM -= (<S>) | STOP")
    production = parser_ir.productions[0]
    alternative = production.alternatives[0]
    dispatch = alternative.operations[2]
    assert isinstance(dispatch, Dispatch)
    resolved = ResolvedRegion(
        dispatch.branches[0].operations,
        dispatch.branches[0].result_index,
        dispatch.source_span,
    )
    nested_ir = replace(
        parser_ir,
        productions=(
            replace(
                production,
                alternatives=(
                    replace(
                        alternative,
                        operations=(*alternative.operations[:2], resolved),
                    ),
                    *production.alternatives[1:],
                ),
            ),
            *parser_ir.productions[1:],
        ),
    )
    direct = generate_python_semantic_parser(source, nested_ir, {"start": "S"})
    analysis = plan_execution(nested_ir)
    outer = next(
        item
        for item in analysis.recursion_plan.sequence_liveness
        if item.site == IrSite("S", 0, ())
    )

    _, result = _execute(
        direct.module_text,
        [Token("ITEM"), Token("ITEM"), Token("STOP")],
    )

    assert outer.live_after == tuple(frozenset({0}) for _ in outer.live_after)
    assert analysis.recursion_plan.sites == ()
    assert result is True


def test_direct_nested_discarded_call_does_not_adopt_a_non_none_base_result() -> None:
    direct, parser_ir, _ = _generate("<S> ::= ITEM -= (<S>) | := Истина STOP")
    analysis = plan_execution(parser_ir)
    outer = next(
        item
        for item in analysis.recursion_plan.sequence_liveness
        if item.site == IrSite("S", 0, ())
    )

    _, result = _execute(
        direct.module_text,
        [Token("ITEM"), Token("ITEM"), Token("STOP")],
    )

    assert outer.live_after == (frozenset(), frozenset())
    assert result is None
    assert analysis.recursion_plan.result_flow == (
        ResultFlowFact(
            IrSite(
                "S",
                0,
                (("operation", 1), ("branch", 0), ("operation", 0)),
            ),
            False,
        ),
    )
    assert analysis.recursion_plan.sites == ()


def test_direct_nested_discarded_call_does_not_adopt_an_implicit_constructor() -> None:
    direct, parser_ir, _ = _generate("<S> ::= ITEM -= (<S>) | @End STOP")
    analysis = plan_execution(parser_ir)

    _, result = _execute(
        direct.module_text,
        [Token("ITEM"), Token("ITEM"), Token("STOP")],
    )

    assert result is None
    assert analysis.recursion_plan.sites == ()


def test_direct_nested_resolved_discarded_call_does_not_adopt_a_non_none_base_result() -> None:
    direct, parser_ir, source = _generate("<S> ::= ITEM -= (<S>) | := Истина STOP")
    production = parser_ir.productions[0]
    alternative = production.alternatives[0]
    dispatch = alternative.operations[1]
    assert isinstance(dispatch, Dispatch)
    resolved = ResolvedRegion(
        dispatch.branches[0].operations,
        dispatch.branches[0].result_index,
        dispatch.source_span,
    )
    nested_ir = replace(
        parser_ir,
        productions=(
            replace(
                production,
                alternatives=(
                    replace(
                        alternative,
                        operations=(alternative.operations[0], resolved),
                    ),
                    *production.alternatives[1:],
                ),
            ),
            *parser_ir.productions[1:],
        ),
    )
    direct = generate_python_semantic_parser(source, nested_ir, {"start": "S"})
    analysis = plan_execution(nested_ir)

    _, result = _execute(
        direct.module_text,
        [Token("ITEM"), Token("ITEM"), Token("STOP")],
    )

    assert result is None
    assert analysis.recursion_plan.result_flow[0].propagates_unchanged is False
    assert analysis.recursion_plan.sites == ()


def test_direct_nested_propagated_call_keeps_a_non_none_base_iterative() -> None:
    direct, parser_ir, _ = _generate("<S> ::= (ITEM <S>) | := Истина STOP")
    analysis = plan_execution(parser_ir)
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()
    original_limit = sys.getrecursionlimit()

    assert parser.parse([Token("ITEM") for _ in range(1_500)] + [Token("STOP")], "start") is True
    assert sys.getrecursionlimit() == original_limit
    assert analysis.recursion_plan.result_flow[0].propagates_unchanged is True
    assert analysis.recursion_plan.sites[0].kind == "tail_loop"


def test_direct_nested_discarded_syntax_only_call_stays_iterative() -> None:
    direct, parser_ir, _ = _generate("<S> ::= ITEM -= (<S>) | STOP")
    analysis = plan_execution(parser_ir)
    parser = _execute_without_parse(direct.module_text)["GeneratedParser"]()
    original_limit = sys.getrecursionlimit()

    assert parser.parse([Token("ITEM") for _ in range(5_000)] + [Token("STOP")], "start") is None
    assert sys.getrecursionlimit() == original_limit
    assert analysis.recursion_plan.result_flow[0].propagates_unchanged is False
    assert analysis.recursion_plan.sites[0].kind == "tail_loop"


@pytest.mark.parametrize(
    "grammar",
    (
        "<S> ::= (ITEM <S>) END | ПУСТО",
        "<S> ::= @Node Value = ITEM (<S>) | @End STOP",
    ),
    ids=("not-final-after-region", "constructor-still-live-in-region"),
)
def test_direct_nested_recursion_does_not_transform_non_tail_or_live_sites(
    grammar: str,
) -> None:
    _, parser_ir, _ = _generate(grammar)

    assert plan_execution(parser_ir).recursion_plan.sites == ()


@pytest.mark.parametrize(
    ("grammar", "tokens", "property_name"),
    (
        (
            "<S> ::= <Seed> Type => <Wrapper>\n"
            "<Seed> ::= @Seed SEED\n"
            "<Wrapper> ::= @Wrapper WRAPPER",
            [Token("SEED", start=0, end=4), Token("WRAPPER", start=5, end=12)], "Type",
        ),
        (
            "<S> ::= <Seed> Type => <Wrapper>?\n"
            "<Seed> ::= @Seed SEED\n"
            "<Wrapper> ::= @Wrapper WRAPPER",
            [Token("SEED", start=0, end=4), Token("WRAPPER", start=5, end=12)], "Type",
        ),
        (
            "<S> ::= <Seed> Items +=> <Wrapper>\n"
            "<Seed> ::= @Seed SEED\n"
            "<Wrapper> ::= @Wrapper WRAPPER",
            [Token("SEED", start=0, end=4), Token("WRAPPER", start=5, end=12)], "Items",
        ),
    ),
    ids=("required", "optional-present", "prepend"),
)
def test_direct_wrap_values_preserve_property_and_seed(
    grammar: str,
    tokens: list[Token],
    property_name: str,
) -> None:
    direct, _, _ = _generate(grammar)

    direct_namespace, direct_result = _execute(direct.module_text, tokens)

    assert type(direct_result) is direct_namespace["Wrapper"]
    assert tuple(field.name for field in fields(direct_result)) == (
        property_name,
        "span",
    )
    seed = getattr(direct_result, property_name)
    if property_name == "Items":
        assert len(seed) == 1
        seed = seed[0]
    assert type(seed) is direct_namespace["Seed"]
    assert (seed.span, direct_result.span) == (
        direct_namespace["SourceSpan"](0, 4),
        direct_namespace["SourceSpan"](5, 12),
    )


def test_direct_optional_wrap_exit_returns_the_seed_identity() -> None:
    grammar = (
        "<S> ::= <Seed> Type => <Wrapper>?\n"
        "<Seed> ::= @Seed SEED\n"
        "<Wrapper> ::= @Wrapper WRAPPER"
    )
    direct, _, _ = _generate(grammar)

    direct_namespace, direct_result = _execute(
        direct.module_text,
        [Token("SEED", start=3, end=7)],
    )

    assert type(direct_result) is direct_namespace["Seed"]
    assert tuple(field.name for field in fields(direct_result)) == ("span",)
    assert direct_result.span == direct_namespace["SourceSpan"](3, 7)


@pytest.mark.parametrize(
    ("token_type", "constructor"),
    (("FIRST", "First"), ("SECOND", "Second")),
)
def test_direct_wrap_preserves_a_multi_constructor_wrapper_schema(
    token_type: str,
    constructor: str,
) -> None:
    grammar = (
        "<S> ::= <Seed> Type => <Wrapper>\n"
        "<Seed> ::= @Seed Value = SEED\n"
        "<Wrapper> ::= @First FIRST | @Second SECOND"
    )
    direct, _, _ = _generate(grammar)
    tokens = [Token("SEED", start=0, end=4), Token(token_type, start=5, end=11)]

    namespace, direct_result = _execute(direct.module_text, tokens)

    assert type(direct_result) is namespace[constructor]
    assert tuple(field.name for field in fields(direct_result)) == ("Type", "span")
    assert type(direct_result.Type) is namespace["Seed"]
    assert tuple(field.name for field in fields(direct_result.Type)) == ("Value", "span")
    assert direct_result.Type.Value == "SEED"
    assert (direct_result.Type.span, direct_result.span) == (
        namespace["SourceSpan"](0, 4),
        namespace["SourceSpan"](5, 11),
    )


@pytest.mark.parametrize(
    ("text", "constructor"),
    [("SEED ITEM", "Leaf"), ("SEED ITEM + ITEM", "Binary")],
)
def test_direct_wrap_decorates_both_left_fold_results(text: str, constructor: str) -> None:
    direct, _, _ = _generate(
        "<S> ::= <Seed> Owner => <R>\n"
        "<Seed> ::= @Seed SEED\n"
        "<R> ::= @Binary Left = <R> '+' Right = ITEM | @Leaf Value = ITEM"
    )
    namespace, result = _execute(direct.module_text, [Token(t) for t in text.split()])

    assert type(result) is namespace[constructor]
    assert type(result.Owner) is namespace["Seed"]
    assert [(node.name, tuple(f.name for f in node.fields)) for node in direct.ast_schema] == [
        ("Seed", ()),
        ("Leaf", ("Owner", "Value")),
        ("Binary", ("Owner", "Left", "Right")),
    ]
    if constructor == "Binary":
        assert result.Left.Owner is None
        assert result.Left.Value == result.Right == "ITEM"
    else:
        assert result.Value == "ITEM"


def test_recognition_only_fold_keeps_first_value_and_still_consumes_the_suffix():
    direct, _, _ = _generate("<S> ::= <S> '+' <T> | <T>\n<T> ::= &NUMBER")
    namespace = _execute_without_parse(direct.module_text)
    parser = namespace["GeneratedParser"]()
    first = CountingToken(1)
    second = CountingToken(2)

    assert parser.parse([first, Token("+"), second], "start") == 1
    assert parser._position == 3
    assert (first.value_reads, second.value_reads) == (1, 1)


def test_direct_left_fold_is_iterative_and_exact_for_2000_operators() -> None:
    grammar = (
        "<S> ::= <Expr>\n"
        "<Expr> ::= @Binary Left = <Expr> Operator = '+' Right = <Term> | <Term>\n"
        "<Term> ::= @Term Value = ITEM"
    )
    direct, _, _ = _generate(grammar)
    tokens = [Token("ITEM", start=0, end=1)]
    for index in range(2_000):
        offset = 1 + index * 2
        tokens.extend(
            (Token("+", start=offset, end=offset + 1), Token("ITEM", start=offset + 1, end=offset + 2))
        )

    direct_namespace = _execute_without_parse(direct.module_text)
    direct_result = direct_namespace["GeneratedParser"]().parse(tokens, "start")

    def fold_spine(value: object) -> tuple[object, ...]:
        items = []
        while type(value).__name__ == "Binary":
            items.append(
                (
                    value.span.start,
                    value.span.end,
                    value.Operator,
                    type(value.Right).__name__,
                    value.Right.Value,
                )
            )
            value = value.Left
        return tuple(items), type(value).__name__, value.Value

    spine, root_type, root_value = fold_spine(direct_result)
    assert len(spine) == 2_000
    assert spine[0] == (0, 4_001, "+", "Term", "ITEM")
    assert spine[-1] == (0, 3, "+", "Term", "ITEM")
    assert (root_type, root_value) == ("Term", "ITEM")
    assert "fold_accumulator" in direct.module_text


def test_merged_group_keeps_its_slot_and_executes_the_discarded_constructor() -> None:
    from parsergen.parser_ir import ConstructNode

    _, ir, source = _generate("<S> ::= (&A | &B)")
    production, = ir.productions
    alternative, = production.alternatives
    group, = alternative.operations
    first, second = group.branches
    constructor = ConstructNode("Discarded", first.source_span)
    first = replace(first, operations=(*first.operations, constructor))
    group = replace(group, branches=(first, second))
    production = replace(production, alternatives=(replace(alternative, operations=(group,)),))
    generated = generate_python_semantic_parser(
        source, replace(ir, productions=(production,)), {"start": "S"}
    )
    namespace = _execute_without_parse(generated.module_text)
    calls = []
    _record_constructor_calls(namespace, "Discarded", calls)

    result = namespace["GeneratedParser"]().parse([Token("A", end=1, value=42)], "start")

    assert result == 42
    assert calls == [("Discarded", (0, 1))]
