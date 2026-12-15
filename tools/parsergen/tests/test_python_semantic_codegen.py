from __future__ import annotations

from dataclasses import dataclass, FrozenInstanceError, replace
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest

from parsergen import generate_python_semantic_parser as public_generate
from parsergen.analysis import compute_analysis
from parsergen.decision_dag import CommitAlternative, ImmediateError
from parsergen.direct_render_analysis import ExecutionProfile, plan_execution
from parsergen.grammar_parser import parse_grammar
from parsergen.parser_ir import build_parser_ir
from parsergen.python_semantic_codegen import AstFieldSchema, generate_python_semantic_parser
from parsergen.resolver import resolve_grammar


@dataclass(frozen=True)
class Token:
    type: str
    text: str = ""
    start: int = 0
    end: int = 0
    value: object | None = None


def _build_ir(source: str, *, k: int = 1):
    parsed = parse_grammar(source, "grammar.txt")
    assert parsed.diagnostics == ()
    assert parsed.grammar is not None
    assert parsed.source_grammar is not None
    assert parsed.lowering is not None
    resolved = resolve_grammar(parsed.grammar)
    assert resolved.diagnostics == ()
    assert resolved.grammar is not None
    analysis = compute_analysis(resolved.grammar, k, ("S",))
    parser_ir = build_parser_ir(
        parsed.source_grammar,
        parsed.lowering,
        resolved.grammar,
        analysis,
        entrypoint_productions=("S",),
    )
    return parsed, parser_ir


def _generate(source: str, *, k: int = 1):
    parsed, parser_ir = _build_ir(source, k=k)
    generated = generate_python_semantic_parser(
        parsed.source_grammar,
        parser_ir,
        {"start": "S"},
    )
    namespace: dict[str, object] = {}
    exec(compile(generated.module_text, "<generated-semantic-parser>", "exec"), namespace)
    return parsed, parser_ir, generated, namespace


def test_generates_distinct_frozen_ast_classes_and_schema() -> None:
    assert public_generate is generate_python_semantic_parser
    _, _, generated, namespace = _generate(
        "#Name ::= ID\n"
        "<S> ::= @Module Title = #Name Items += <Item> "
        "(',' Items += <Item>)* Count ++= MARK Joined ~= #Name "
        "Enabled := Истина\n"
        "<Item> ::= @Item Value = #Name"
    )

    module_class = namespace["Module"]
    item_class = namespace["Item"]
    span_class = namespace["SourceSpan"]
    assert module_class is not item_class
    assert namespace["AST_CLASSES"] == {"Module": module_class, "Item": item_class}
    assert [item.name for item in generated.ast_schema] == ["Module", "Item"]
    assert [(field.name, field.category) for field in generated.ast_schema[0].fields] == [
        ("Title", "scalar"),
        ("Items", "collection"),
        ("Count", "increment"),
        ("Joined", "concat"),
        ("Enabled", "scalar"),
    ]

    span = span_class(0, 4)
    item = item_class("value", span)
    node = module_class("title", (item,), 1, "tail", True, span)
    assert node.Items == (item,)
    assert node.span == span
    assert not hasattr(node, "node_type")
    with pytest.raises(FrozenInstanceError):
        node.Title = "changed"


def test_generation_is_deterministic_and_rejects_incompatible_ir() -> None:
    parsed, parser_ir, first, _ = _generate("<S> ::= @Node Value = ITEM")
    second = generate_python_semantic_parser(
        parsed.source_grammar,
        parser_ir,
        {"start": "S"},
    )
    assert first == second

    other, _, _, _ = _generate("<S> ::= @Other Value = ITEM")
    assert other.source_grammar is not None
    with pytest.raises(ValueError, match="source grammar"):
        generate_python_semantic_parser(
            other.source_grammar,
            parser_ir,
            {"start": "S"},
        )


def test_generated_module_is_direct_and_has_stable_consumer_seams() -> None:
    text = _generate("<S> ::= @Node Value = ITEM")[2].module_text

    forbidden = (
        "PRODUCTIONS =",
        "DECISIONS =",
        "class _Frame",
        "_run_sequence",
        "_run_operation",
        "_deliver",
        "_start_call",
    )
    required_fragment = '''PARSERGEN_BACKEND_ID = "python-semantic-direct-v1"

# <parsergen:artifact-metadata>
# </parsergen:artifact-metadata>

# <parsergen:source-span>
@dataclass(frozen=True, slots=True)
class SourceSpan:
    start: int
    end: int
# </parsergen:source-span>'''
    assert required_fragment in text
    assert text.count("# <parsergen:source-span>") == 1
    assert text.count("# </parsergen:source-span>") == 1
    assert text.count("# <parsergen:artifact-metadata>") == 1
    assert text.count("# </parsergen:artifact-metadata>") == 1
    assert all(symbol not in text for symbol in forbidden)
    assert "import parsergen" not in text


def test_generated_module_imports_and_parses_without_parsergen_on_pythonpath() -> None:
    text = _generate("<S> ::= @Node Value = ITEM")[2].module_text
    with tempfile.TemporaryDirectory() as temporary_directory:
        module_path = Path(temporary_directory) / "standalone_generated.py"
        module_path.write_text(text, encoding="utf-8")
        environment = os.environ.copy()
        environment["PYTHONPATH"] = ""
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                "import standalone_generated; "
                "Token = type('Token', (), {'type': 'ITEM', 'text': 'value', "
                "'start': 0, 'end': 5, 'value': None}); "
                "value = standalone_generated.GeneratedParser().parse([Token()], 'start'); "
                "assert value.Value == 'ITEM'",
            ],
            cwd=temporary_directory,
            env=environment,
            capture_output=True,
            text=True,
        )
    assert completed.returncode == 0, completed.stderr


def test_generated_module_bytes_are_hash_seed_deterministic() -> None:
    script = """
import hashlib
from parsergen.analysis import compute_analysis
from parsergen.grammar_parser import parse_grammar
from parsergen.parser_ir import build_parser_ir
from parsergen.python_semantic_codegen import generate_python_semantic_parser
from parsergen.resolver import resolve_grammar

parsed = parse_grammar('<S> ::= @Node Value = ITEM', 'grammar.txt')
resolved = resolve_grammar(parsed.grammar)
analysis = compute_analysis(resolved.grammar, 1, ('S',))
parser_ir = build_parser_ir(parsed.source_grammar, parsed.lowering, resolved.grammar, analysis, entrypoint_productions=('S',))
generated = generate_python_semantic_parser(parsed.source_grammar, parser_ir, {'start': 'S'})
print(hashlib.sha256(generated.module_text.encode('utf-8')).hexdigest())
"""
    outputs = []
    for seed in (1, 3):
        environment = os.environ.copy()
        environment["PYTHONHASHSEED"] = str(seed)
        environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
        completed = subprocess.run(
            [sys.executable, "-c", script],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(completed.stdout.strip())
    assert outputs[0] == outputs[1]


def test_schema_errors_are_deterministic_for_multi_constructor_wrap() -> None:
    script = """
from parsergen.analysis import compute_analysis
from parsergen.grammar_parser import parse_grammar
from parsergen.parser_ir import build_parser_ir
from parsergen.python_semantic_codegen import generate_python_semantic_parser
from parsergen.resolver import resolve_grammar

source = (
    "<S> ::= <Seed> Child => <Wrapper>?\\n"
    "<Seed> ::= @Seed Value = SEED\\n"
    "<Wrapper> ::= @Zulu Child += Z | @Alpha Child += A"
)
parsed = parse_grammar(source, "grammar.txt")
resolved = resolve_grammar(parsed.grammar)
analysis = compute_analysis(resolved.grammar, 1, ("S",))
parser_ir = build_parser_ir(
    parsed.source_grammar,
    parsed.lowering,
    resolved.grammar,
    analysis,
    entrypoint_productions=("S",),
)
try:
    generate_python_semantic_parser(
        parsed.source_grammar,
        parser_ir,
        {"start": "S"},
    )
except ValueError as error:
    print(error)
"""
    outputs = []
    for seed in (1, 3):
        environment = os.environ.copy()
        environment["PYTHONHASHSEED"] = str(seed)
        environment["PYTHONPATH"] = str(Path(__file__).parents[1] / "src")
        completed = subprocess.run(
            [sys.executable, "-c", script],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.append(completed.stdout.strip())

    assert outputs == [
        "field Alpha.Child has incompatible binding categories",
        "field Alpha.Child has incompatible binding categories",
    ]


def test_wrapper_schema_does_not_revisit_productions_for_every_path() -> None:
    class CountedAlternatives(tuple):
        visits = 0

        def __iter__(self):
            self.visits += 1
            return super().__iter__()

    def leaf_visits(depth: int) -> int:
        source = "\n".join((
            "<S> ::= <Seed> Child => <P0>",
            "<Seed> ::= @Seed SEED",
            *(f"<P{i}> ::= -= A{i} <P{i+1}> | -= B{i} <P{i+1}>" for i in range(depth)),
            f"<P{depth}> ::= @Leaf END",
        ))
        _, ir = _build_ir(source)
        leaf = ir.productions[-1]
        counted = CountedAlternatives(leaf.alternatives)
        ir = replace(ir, productions=(
            *ir.productions[:-1], replace(leaf, alternatives=counted)
        ))
        generated = public_generate(ir.source_grammar, ir, {"start": "S"})
        schema = {node.name: node for node in generated.ast_schema}
        assert [field.name for field in schema["Leaf"].fields] == ["Child"]
        return counted.visits

    # Six extra diamonds add 64 times as many paths to the same leaf.
    assert leaf_visits(10) == leaf_visits(4) > 0


def test_wrapper_schema_rejects_missing_targets_despite_another_constructor() -> None:
    _, ir = _build_ir(
        "<S> ::= <Seed> Child => <Choice>\n"
        "<Seed> ::= @Seed SEED\n"
        "<Choice> ::= -= A <Other> | @Main B\n"
        "<Other> ::= @Other OTHER"
    )
    ir = replace(ir, productions=tuple(p for p in ir.productions if p.name != "Other"))

    with pytest.raises(ValueError, match="unknown production 'Other'"):
        public_generate(ir.source_grammar, ir, {"start": "S"})


@pytest.mark.parametrize(
    ("body", "child_fields"),
    [
        ("B", ()),
        ("Owner += B", (AstFieldSchema("Owner", "collection"),)),
    ],
)
def test_wrapper_schema_preserves_discarded_child_fields(
    body: str, child_fields: tuple[AstFieldSchema, ...],
) -> None:
    _, _, generated, namespace = _generate(
        "<S> ::= <Seed> Owner => <R>\n"
        "<Seed> ::= @Seed SEED\n"
        "<R> ::= @Parent A <Child>\n"
        f"<Child> ::= @Child {body}"
    )
    assert [(node.name, node.fields) for node in generated.ast_schema] == [
        ("Seed", ()),
        ("Parent", (AstFieldSchema("Owner", "scalar"),)),
        ("Child", child_fields),
    ]
    parser = namespace["GeneratedParser"]()
    result = parser.parse([Token("SEED"), Token("A"), Token("B")], "start")
    assert type(result) is namespace["Parent"]
    assert type(result.Owner) is namespace["Seed"]


def test_wrapper_schema_ignores_nested_optional_results_under_a_constructor() -> None:
    _, _, generated, namespace = _generate(
        "<S> ::= <Seed> Owner => <R>\n"
        "<Seed> ::= @Seed SEED\n"
        "<R> ::= @Parent A (<First> | <Second>)?\n"
        "<First> ::= @First B\n"
        "<Second> ::= @Second C"
    )
    assert {node.name: node.fields for node in generated.ast_schema} == {
        "Seed": (),
        "Parent": (AstFieldSchema("Owner", "scalar"),),
        "First": (),
        "Second": (),
    }
    parser = namespace["GeneratedParser"]()
    for text in ("SEED A", "SEED A B", "SEED A C"):
        result = parser.parse([Token(t) for t in text.split()], "start")
        assert type(result) is namespace["Parent"]
        assert type(result.Owner) is namespace["Seed"]


def test_wrapper_schema_rejects_incompatible_field_on_actual_target() -> None:
    with pytest.raises(ValueError, match=r"field Parent\.Owner has incompatible binding categories"):
        _generate(
            "<S> ::= <Seed> Owner => <R>\n"
            "<Seed> ::= @Seed SEED\n"
            "<R> ::= @Parent Owner += A"
        )


def test_unreachable_optional_wrap_declares_its_class_without_writing_a_field() -> None:
    _, ir = _build_ir(
        "<S> ::= @Safe OK | <Seed> Owner => <R>?\n"
        "<Seed> ::= @Seed SEED\n"
        "<R> ::= @Parent Owner += A"
    )
    start, *others = ir.productions
    decision = start.decision
    nodes = tuple(
        ImmediateError(("OK",))
        if isinstance(node, CommitAlternative) and node.outcome.alternative == 2
        else node
        for node in decision.dag.nodes
    )
    start = replace(start, decision=replace(decision, dag=replace(decision.dag, nodes=nodes)))
    ir = replace(ir, productions=(start, *others))

    generated = public_generate(ir.source_grammar, ir, {"start": "S"}, plan=plan_execution(ir))
    assert {node.name: node.fields for node in generated.ast_schema} == {
        "Safe": (),
        "Parent": (AstFieldSchema("Owner", "collection"),),
        "Seed": (),
    }


def test_wrapper_schema_follows_nested_binding_value_and_seed() -> None:
    _, ir = _build_ir(
        "<S> ::= @Root Part = (START | ELSE) | <Seed> Owner => <R>? | <Seed> Previous => <End>\n"
        "<Seed> ::= @Seed SEED\n"
        "<R> ::= @Parent Name = A\n"
        "<End> ::= @End B",
        k=2,
    )
    # Nest the optional decorator as the seed of the required one. The only
    # declaration of Parent now lives inside the first branch of Part.
    start, *others = ir.productions
    root, inner, outer = start.alternatives
    construct, binding = root.operations
    first, second = binding.value.branches
    nested = replace(outer.operations[0], seed=inner.operations[0])
    branch = replace(first.value, operations=(*first.value.operations, nested), result_index=1)
    dispatch = replace(binding.value, branches=(replace(first, value=branch), second))
    root = replace(root, operations=(construct, replace(binding, value=dispatch)))
    start = replace(start, alternatives=(root,), decision=None)
    ir = replace(ir, productions=(start, *others))

    generated = public_generate(ir.source_grammar, ir, {"start": "S"})
    assert [(node.name, tuple(f.name for f in node.fields)) for node in generated.ast_schema] == [
        ("Root", ("Part",)),
        ("Parent", ("Name", "Owner")),
        ("Seed", ()),
        ("End", ("Previous",)),
    ]
    namespace = {}
    exec(compile(generated.module_text, "<nested-parser>", "exec"), namespace)
    parser = namespace["GeneratedParser"]()
    result = parser.parse([Token(t) for t in ("START", "SEED", "A", "B")], "start")
    assert result.Part.Previous.Name == "A"
    assert type(result.Part.Previous.Owner) is namespace["Seed"]


@pytest.mark.parametrize("body", ["(<Left> | -= R <Right>)", "(<Left> | -= R <Right>)?"])
def test_wrapper_schema_follows_the_result_of_each_group_branch(body: str) -> None:
    _, _, _, namespace = _generate(
        "<S> ::= <Seed> Child => <Choice>\n"
        "<Seed> ::= @Seed SEED\n"
        f"<Choice> ::= {body}\n"
        "<Left> ::= @Left LEFT\n"
        "<Right> ::= @Right RIGHT"
    )
    parser = namespace["GeneratedParser"]()
    for text, name in (("SEED LEFT", "Left"), ("SEED R RIGHT", "Right")):
        result = parser.parse([Token(t) for t in text.split()], "start")
        assert type(result) is namespace[name]
        assert type(result.Child) is namespace["Seed"]


def test_mutually_recursive_wrappers_reach_all_constructors_from_both_sides() -> None:
    _, _, _, namespace = _generate(
        "<S> ::= -= X <Seed> First => <A> | -= Y <Seed> Second => <B>\n"
        "<Seed> ::= @Seed SEED\n"
        "<A> ::= -= TOB <B> | @ALeaf AEND\n"
        "<B> ::= -= TOA <A> | @BLeaf BEND"
    )
    parser = namespace["GeneratedParser"]()
    for text, leaf, field in (
        ("X SEED TOB BEND", "BLeaf", "First"),
        ("Y SEED TOA AEND", "ALeaf", "Second"),
        ("X SEED TOB TOA AEND", "ALeaf", "First"),
        ("Y SEED BEND", "BLeaf", "Second"),
    ):
        result = parser.parse([Token(t) for t in text.split()], "start")
        assert type(result) is namespace[leaf]
        assert type(getattr(result, field)) is namespace["Seed"]


@pytest.mark.parametrize(("prefix_length", "repeated"), [(100, False), (96, True)])
def test_python_rejects_excessive_indentation_in_a_verified_plan(
    prefix_length: int, repeated: bool
) -> None:
    prefix = "Q " * prefix_length
    choice = f"{prefix}A | {prefix}B"
    body = f"({choice})*" if repeated else choice
    _, ir = _build_ir("<S> ::= " + body, k=prefix_length + 1)
    plan = plan_execution(ir, ExecutionProfile(max_inline_probe_depth=1000))

    with pytest.raises(ValueError, match="Python.*indentation"):
        public_generate(ir.source_grammar, ir, {"start": "S"}, plan=plan)


def test_python_allows_a_large_probe_budget_when_the_emitted_blocks_fit() -> None:
    prefix = "Q " * 96
    _, ir = _build_ir(f"<S> ::= {prefix}A | {prefix}B", k=97)
    plan = plan_execution(ir, ExecutionProfile(max_inline_probe_depth=1000))
    generated = public_generate(ir.source_grammar, ir, {"start": "S"}, plan=plan)
    namespace = {}
    exec(compile(generated.module_text, "<deep-parser>", "exec"), namespace)

    parser = namespace["GeneratedParser"]()
    parser.parse([Token("Q")] * 96 + [Token("B")], "start")
    assert parser._position == 97


def test_malformed_ir_reports_unknown_value_production() -> None:
    parsed, parser_ir, _, _ = _generate(
        "<S> ::= <Seed> Child => <Wrapper>\n"
        "<Seed> ::= @Seed Value = SEED\n"
        "<Wrapper> ::= @Wrapper WRAP"
    )
    production = parser_ir.productions[0]
    alternative = production.alternatives[0]
    wrap = alternative.operations[0]
    missing_value = replace(
        wrap.value,
        symbol=replace(wrap.value.symbol, name="Missing"),
    )
    malformed = replace(
        parser_ir,
        productions=(
            replace(
                production,
                alternatives=(
                    replace(
                        alternative,
                        operations=(replace(wrap, value=missing_value),),
                    ),
                ),
            ),
            *parser_ir.productions[1:],
        ),
    )

    with pytest.raises(ValueError, match="unknown production 'Missing'"):
        generate_python_semantic_parser(
            parsed.source_grammar,
            malformed,
            {"start": "S"},
        )


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("<S> ::= @GeneratedParser Value = ITEM", "reserved"),
        ("<S> ::= @ENTRYPOINTS Value = ITEM", "reserved"),
        ("<S> ::= @PRODUCTIONS Value = ITEM", "reserved"),
        ("<S> ::= @DECISIONS Value = ITEM", "reserved"),
        ("<S> ::= @NODE_DEFAULTS Value = ITEM", "reserved"),
        ("<S> ::= @_Builder Value = ITEM", "reserved"),
        ("<S> ::= @_Frame Value = ITEM", "reserved"),
        ("<S> ::= @Node span = ITEM", "reserved"),
        ("<S> ::= @Node items = ITEM", "reserved"),
    ],
)
def test_rejects_reserved_generated_names(source: str, message: str) -> None:
    parsed = parse_grammar(source, "grammar.txt")
    assert parsed.grammar is not None
    assert parsed.source_grammar is not None
    assert parsed.lowering is not None
    resolved = resolve_grammar(parsed.grammar)
    assert resolved.grammar is not None
    analysis = compute_analysis(resolved.grammar, 1, ("S",))
    parser_ir = build_parser_ir(
        parsed.source_grammar,
        parsed.lowering,
        resolved.grammar,
        analysis,
        entrypoint_productions=("S",),
    )

    with pytest.raises(ValueError, match=message):
        generate_python_semantic_parser(
            parsed.source_grammar,
            parser_ir,
            {"start": "S"},
        )


def test_parses_constructor_bindings_constants_and_input_span() -> None:
    _, _, _, namespace = _generate(
        "#Name ::= ID\n"
        "<S> ::= @Assignment Name = #Name '=' Number = &NUMBER "
        "Enabled := Истина"
    )
    parser = namespace["GeneratedParser"]()

    node = parser.parse(
        [
            Token("ID", "Total", 0, 5),
            Token("=", "=", 6, 7),
            Token("NUMBER", "42", 8, 10, 42),
        ],
        "start",
    )

    assert type(node) is namespace["Assignment"]
    assert node.Name == "Total"
    assert node.Number == 42
    assert node.Enabled is True
    assert node.span == namespace["SourceSpan"](0, 10)


def test_child_span_ends_at_consumed_token_not_next_token_start() -> None:
    _, _, _, namespace = _generate(
        "#Name ::= ID\n"
        "<S> ::= @Assignment Target = <Target> '=' Value = <Target>\n"
        "<Target> ::= @Target Name = #Name"
    )

    node = namespace["GeneratedParser"]().parse(
        [
            Token("ID", "Result", 0, 6),
            Token("=", "=", 17, 18),
            Token("ID", "Value", 26, 31),
        ],
        "start",
    )

    assert node.Target.span == namespace["SourceSpan"](0, 6)
    assert node.Value.span == namespace["SourceSpan"](26, 31)
    assert node.span == namespace["SourceSpan"](0, 31)


def test_transparent_nonterminal_returns_child_ast() -> None:
    _, _, _, namespace = _generate(
        "#Name ::= ID\n<S> ::= <Item>\n<Item> ::= @Item Value = #Name"
    )

    node = namespace["GeneratedParser"]().parse(
        [Token("ID", "value", 4, 9)],
        "start",
    )

    assert type(node) is namespace["Item"]
    assert node.Value == "value"
    assert node.span == namespace["SourceSpan"](4, 9)


def test_generated_semantic_parser_reports_syntax_error_and_full_consumption() -> None:
    _, _, _, namespace = _generate("<S> ::= @Node Value = ITEM")
    parser = namespace["GeneratedParser"]()
    error_type = namespace["GeneratedParseError"]

    with pytest.raises(error_type) as caught:
        parser.parse([Token("OTHER", "secret", 7, 13)], "start")
    assert caught.value.position == 0
    assert caught.value.actual == "OTHER"
    assert caught.value.expected == ("ITEM",)
    assert "secret" not in str(caught.value)

    with pytest.raises(error_type) as caught:
        parser.parse([Token("ITEM", "ok"), Token("ITEM", "extra")], "start")
    assert caught.value.position == 1
    assert caught.value.expected == ("$",)


def test_generated_semantic_parser_uses_k2_decision_dag() -> None:
    _, _, _, namespace = _generate(
        "<S> ::= @AB First = 'a' Second = 'b' "
        "| @AC First = 'a' Second = 'c'",
        k=2,
    )

    node = namespace["GeneratedParser"]().parse(
        [Token("a"), Token("c")],
        "start",
    )

    assert type(node) is namespace["AC"]
    assert node.First == "a"
    assert node.Second == "c"


def test_executes_dispatch_optional_repeat_concat_and_increment() -> None:
    _, _, _, namespace = _generate(
        "#Name ::= ID\n"
        "<S> ::= @List Choice = (A | B) Maybe = FLAG? "
        "Items += ITEM (',' Items += ITEM)* "
        "Path ~= #Name (Path ~= '.' Path ~= #Name)* "
        "(Count ++= MARK)*"
    )
    parser = namespace["GeneratedParser"]()

    node = parser.parse(
        [
            Token("B"),
            Token("ITEM", "first"),
            Token(","),
            Token("ITEM", "second"),
            Token("ID", "Root"),
            Token(".", "."),
            Token("ID", "Leaf"),
            Token("MARK"),
            Token("MARK"),
        ],
        "start",
    )

    assert node.Choice == "B"
    assert node.Maybe is None
    assert node.Items == ("ITEM", "ITEM")
    assert node.Path == "Root.Leaf"
    assert node.Count == 2


def test_optional_present_and_long_repeat_are_iterative() -> None:
    _, _, _, namespace = _generate(
        "<S> ::= @List Maybe = FLAG? Items += ITEM (',' Items += ITEM)*"
    )
    parser = namespace["GeneratedParser"]()
    tokens = [Token("FLAG"), Token("ITEM")]
    tokens.extend(
        token
        for _ in range(4_999)
        for token in (Token(","), Token("ITEM"))
    )
    original_limit = sys.getrecursionlimit()

    node = parser.parse(tokens, "start")

    assert node.Maybe == "FLAG"
    assert len(node.Items) == 5_000
    assert sys.getrecursionlimit() == original_limit


def test_required_and_optional_wrap_return_frozen_wrapper_nodes() -> None:
    _, _, _, required_namespace = _generate(
        "<S> ::= <Seed> Child => <Wrapper>\n"
        "<Seed> ::= @Seed Value = SEED\n"
        "<Wrapper> ::= @Wrapper WRAP"
    )
    required = required_namespace["GeneratedParser"]().parse(
        [Token("SEED", start=0, end=4), Token("WRAP", start=5, end=9)],
        "start",
    )
    assert type(required) is required_namespace["Wrapper"]
    assert type(required.Child) is required_namespace["Seed"]
    assert required.Child.Value == "SEED"

    _, _, _, optional_namespace = _generate(
        "<S> ::= <Seed> Child => <Wrapper>?\n"
        "<Seed> ::= @Seed Value = SEED\n"
        "<Wrapper> ::= @Wrapper WRAP"
    )
    parser = optional_namespace["GeneratedParser"]()
    seed = parser.parse([Token("SEED", start=0, end=4)], "start")
    wrapped = parser.parse(
        [Token("SEED", start=0, end=4), Token("WRAP", start=5, end=9)],
        "start",
    )
    assert type(seed) is optional_namespace["Seed"]
    assert type(wrapped) is optional_namespace["Wrapper"]
    assert type(wrapped.Child) is optional_namespace["Seed"]
    assert wrapped.span == optional_namespace["SourceSpan"](5, 9)


def test_direct_left_recursion_builds_left_associative_ast_iteratively() -> None:
    _, _, _, namespace = _generate(
        "<S> ::= <Expr>\n"
        "<Expr> ::= @Binary Left = <Expr> Operator = '+' Right = <Term> | <Term>\n"
        "<Term> ::= @Term Value = ITEM"
    )
    parser = namespace["GeneratedParser"]()
    tokens = [Token("ITEM", start=0, end=1)]
    tokens.extend(
        token
        for index in range(1, 2_000)
        for token in (
            Token("+", start=index * 2 - 1, end=index * 2),
            Token("ITEM", start=index * 2, end=index * 2 + 1),
        )
    )
    original_limit = sys.getrecursionlimit()

    node = parser.parse(tokens, "start")

    assert type(node) is namespace["Binary"]
    assert type(node.Left) is namespace["Binary"]
    assert type(node.Right) is namespace["Term"]
    assert node.span == namespace["SourceSpan"](0, 3_999)
    assert sys.getrecursionlimit() == original_limit


def test_root_collection_extend_and_prepend_wrap_use_immutable_tuples() -> None:
    _, _, _, extend_namespace = _generate(
        "<S> ::= @Node Items *= <Values>\n"
        "<Values> ::= @Values += ITEM (',' += ITEM)*"
    )
    extended = extend_namespace["GeneratedParser"]().parse(
        [Token("ITEM"), Token(","), Token("ITEM")],
        "start",
    )
    assert extended.Items == ("ITEM", "ITEM")

    _, _, _, wrap_namespace = _generate(
        "<S> ::= <Base> Elements +=> <Postfix>?\n"
        "<Base> ::= @Base Value = BASE\n"
        "<Postfix> ::= @Postfix POSTFIX"
    )
    wrapped = wrap_namespace["GeneratedParser"]().parse(
        [Token("BASE"), Token("POSTFIX")],
        "start",
    )
    assert type(wrapped) is wrap_namespace["Postfix"]
    assert len(wrapped.Elements) == 1
    assert type(wrapped.Elements[0]) is wrap_namespace["Base"]
