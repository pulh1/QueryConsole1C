from dataclasses import replace

import pytest

from parsergen.decision_dag import CommitAlternative, ExitDecision, ImmediateError
from parsergen.diagnostics import SourcePosition, SourceSpan
from parsergen.direct_render_analysis import ExecutionProfile, plan_execution
from parsergen.parser_ir import (
    BindScalar, ConstructNode, DispatchValue, ParseBranchValue, RepeatLoop,
    ResolvedRegion, ReturnConstant, ValueBranchIr, WrapValue, sequence_result,
)
from parsergen.python_semantic_codegen import generate_python_semantic_parser
from parsergen.recursion_plan import IrSite, child_site
from parsergen.result_analysis import analyze_results
from tests.test_direct_render_analysis import (
    SPECIALIZED_GRAMMAR, _build_ir, _diamonds, _replace_body,
)


ROOT = IrSite("S", 0, (("operation", 0),))


def test_sequence_result_prefers_only_a_direct_constructor_over_a_slot() -> None:
    start = SourcePosition(1, 1, 0)
    span = SourceSpan("result.grammar", start, start)
    node = ConstructNode("Node", span)
    operations = (ReturnConstant("1", span), ResolvedRegion((node,), None, span))

    assert sequence_result((ConstructNode("First", span), *operations, node), 0) is node
    assert sequence_result(operations, 0) == 0
    assert sequence_result(operations, None) is None


def _analyze(ir, budget=32):
    return analyze_results(ir, plan_execution(ir, ExecutionProfile(budget)))


def _without(decision, leaf_type):
    dag = decision.dag
    nodes = tuple(ImmediateError(("END",)) if isinstance(n, leaf_type) else n for n in dag.nodes)
    return replace(decision, dag=replace(dag, nodes=nodes))


def test_only_returned_constructors_are_targets_and_facts_are_immutable() -> None:
    ir = _build_ir(
        "<S> ::= <Seed> Owner => <R>\n"
        "<Seed> ::= @Seed SEED\n"
        "<R> ::= @Parent A <Child>\n"
        "<Child> ::= @Child B"
    )
    facts = _analyze(ir)
    assert tuple(facts.production_constructors) == ("S", "Seed", "R", "Child")
    assert facts.production_constructors == {
        "S": {"Parent"}, "Seed": {"Seed"}, "R": {"Parent"}, "Child": {"Child"},
    }
    assert facts.wrap_targets == {ROOT: {"Parent"}}
    assert isinstance(facts.wrap_targets[ROOT], frozenset)
    assert isinstance(facts.production_constructors["R"], frozenset)
    with pytest.raises(TypeError):
        facts.wrap_targets[ROOT] = frozenset()
    with pytest.raises(TypeError):
        facts.production_constructors["S"] = frozenset()


def test_missing_call_is_reported_even_beside_a_direct_constructor() -> None:
    ir = _build_ir("<S> ::= @Parent A <Child>\n<Child> ::= @Child B")
    with pytest.raises(ValueError, match="unknown production 'Child'"):
        _analyze(replace(ir, productions=ir.productions[:1]))


@pytest.mark.parametrize("base, expected", [("@Node A", {"Node"}), ("A", set())])
def test_mutual_recursion_reaches_a_fixed_point(base, expected) -> None:
    ir = _build_ir(f"<S> ::= -= B <T> | {base}\n<T> ::= -= C <S>")
    assert _analyze(ir).production_constructors == {"S": expected, "T": expected}


def test_specializations_and_optional_seed_have_distinct_receivers() -> None:
    ir = _build_ir(SPECIALIZED_GRAMMAR, k=2)
    wrapper = ir.productions[0].alternatives[0].operations[0]
    branches = tuple(
        replace(b, operations=(replace(b.operations[0], constructor=f"N{i}"), *b.operations[1:]))
        for i, b in enumerate(wrapper.branches)
    )
    wrapper = replace(wrapper, branches=branches)
    facts = _analyze(_replace_body(ir, wrapper))
    assert facts.wrap_targets == {ROOT: {"N0", "N1", "N2", "N3"}}
    assert facts.production_constructors["S"] == {"Base", "N0", "N1", "N2", "N3"}

    no_exit = _without(wrapper.decision, ExitDecision)
    facts = _analyze(_replace_body(ir, replace(wrapper, decision=no_exit)))
    assert facts.production_constructors["S"] == {"N0", "N1", "N2", "N3"}


@pytest.mark.parametrize("suffix", ["", "?"])
def test_merged_group_uses_branch_slots_even_with_a_local_constructor(suffix) -> None:
    ir = _build_ir(f"<S> ::= (<A> | <B>){suffix}\n<A> ::= @A A\n<B> ::= @B B")
    group = ir.productions[0].alternatives[0].operations[0]
    node = ConstructNode("Ignored", group.source_span)
    branches = tuple(replace(b, operations=(*b.operations, node)) for b in group.branches)
    facts = _analyze(_replace_body(ir, replace(group, branches=branches)))
    assert facts.production_constructors["S"] == {"A", "B"}


def test_dispatch_value_uses_selected_slots_inside_branch_values_and_regions() -> None:
    ir = _build_ir("<S> ::= (<A> | <B>)\n<A> ::= @A A\n<B> ::= @B B")
    group = ir.productions[0].alternatives[0].operations[0]
    a, b = (branch.operations[0] for branch in group.branches)
    span = group.source_span
    ops = (a, ConstructNode("Ignored", span), b)
    region = ResolvedRegion(ops, 2, span)
    first, second = group.branches
    branches = (
        ValueBranchIr(first.outcome, ParseBranchValue((a, region, a), 1, span), span),
        ValueBranchIr(second.outcome, ParseBranchValue((a, ReturnConstant("0", span)), 1, span), span),
    )
    value = DispatchValue(group.decision, branches, span)
    wrapper = WrapValue("Owner", False, a, value, span)
    facts = _analyze(_replace_body(ir, wrapper))
    assert facts.wrap_targets == {ROOT: {"B"}}
    assert facts.production_constructors["S"] == {"B"}


@pytest.mark.parametrize("missing", [None, "base", "exit"])
def test_fold_read_in_a_decorator_uses_bases_and_replacing_steps(missing) -> None:
    ir = _build_ir("<S> ::= @Node Left = <S> Right = ITEM | @Leaf ITEM | @Other NUM")
    fold = ir.productions[0].alternatives[0].operations[0]
    step, = fold.recursive_branches
    node, left, right = step.operations
    wrapper = WrapValue("Owner", False, right.value, left.value, step.source_span)
    step = replace(step, operations=(node, left, right, wrapper))
    fold = replace(fold, recursive_branches=(step,))
    if missing == "base":
        fold = replace(fold, base_decision=_without(fold.base_decision, CommitAlternative))
    elif missing == "exit":
        fold = replace(fold, recursive_decision=_without(fold.recursive_decision, ExitDecision))
    facts = _analyze(_replace_body(ir, fold))
    accumulated = {"Leaf", "Other", "Node"}
    assert facts.production_constructors["S"] == (set() if missing else accumulated)
    site = child_site(child_site(ROOT, "recursive_branch", 0), "operation", 3)
    assert facts.wrap_targets == {site: set() if missing == "base" else accumulated}


def test_transparent_suffix_does_not_replace_the_fold_base() -> None:
    ir = _build_ir(
        "<S> ::= <S> '+' <Other> | <Base>\n<Other> ::= @Other OTHER\n<Base> ::= @Base BASE"
    )
    assert _analyze(ir).production_constructors["S"] == {"Base"}


def test_decorator_in_an_unreachable_alternative_has_no_receivers() -> None:
    ir = _build_ir(
        "<S> ::= <Seed> Owner => <R>? | @Fallback STOP\n"
        "<Seed> ::= @Seed SEED\n<R> ::= @R ITEM"
    )
    production, *others = ir.productions
    dag = production.decision.dag
    nodes = tuple(
        ImmediateError(("STOP",)) if isinstance(n, CommitAlternative)
        and n.outcome.alternative == 1 else n for n in dag.nodes
    )
    decision = replace(production.decision, dag=replace(dag, nodes=nodes))
    facts = _analyze(replace(ir, productions=(replace(production, decision=decision), *others)))
    assert facts.production_constructors["S"] == {"Fallback"}
    assert facts.wrap_targets == {ROOT: set()}


@pytest.mark.parametrize("body", [
    "(A | B) <Seed> Owner => <R>",
    "(A | B)* <Seed> Owner => <R>",
    "(<Seed> | <Other>) Owner => <R>",
    "(<Seed> | <Other>) Owner => <R>?",
])
def test_failing_prefix_or_seed_prevents_a_false_decorator_conflict(body) -> None:
    ir = _build_ir(
        f"<S> ::= {body}\n<Seed> ::= @Seed SEED\n<Other> ::= @Other OTHER\n"
        "<R> ::= @Parent Owner += A"
    )
    *prefix, wrapper = ir.productions[0].alternatives[0].operations
    group = prefix[0] if prefix else wrapper.seed
    blocked = ExitDecision if isinstance(group, RepeatLoop) else CommitAlternative
    group = replace(group, decision=_without(group.decision, blocked))
    if prefix:
        ir = _replace_body(ir, group, wrapper)
    else:
        ir = _replace_body(ir, replace(wrapper, seed=group))
    plan = plan_execution(ir)
    facts = analyze_results(ir, plan)
    assert facts.production_constructors["S"] == set()
    assert facts.wrap_targets == {IrSite("S", 0, (("operation", len(prefix)),)): set()}
    generated = generate_python_semantic_parser(ir.source_grammar, ir, {"start": "S"}, plan=plan)
    parent = next(node for node in generated.ast_schema if node.name == "Parent")
    assert [(field.name, field.category) for field in parent.fields] == [("Owner", "collection")]


def test_late_failure_keeps_earlier_decorator_writes_but_cancels_the_result() -> None:
    ir = _build_ir(
        "<S> ::= <Seed> Owner => <R> (A | B)\n<Seed> ::= @Seed SEED\n<R> ::= @Parent ITEM"
    )
    wrapper, suffix = ir.productions[0].alternatives[0].operations
    # A successful recognition-only operation can complete without returning a node.
    assert _analyze(ir).production_constructors["S"] == {"Parent"}
    suffix = replace(suffix, decision=_without(suffix.decision, CommitAlternative))
    facts = _analyze(_replace_body(ir, wrapper, suffix))
    assert facts.wrap_targets == {ROOT: {"Parent"}}
    assert facts.production_constructors["S"] == set()


def test_failing_binding_cancels_even_a_direct_constructor_result() -> None:
    ir = _build_ir(
        "<S> ::= @Holder Field = (A <Seed> | B <Other>)\n"
        "<Seed> ::= @Seed SEED\n<Other> ::= @Other OTHER"
    )
    node, binding = ir.productions[0].alternatives[0].operations
    value = binding.value
    value = replace(value, decision=_without(value.decision, CommitAlternative))
    facts = _analyze(_replace_body(ir, node, replace(binding, value=value)))
    assert facts.production_constructors["S"] == set()


@pytest.mark.parametrize("has_exit", [True, False])
def test_nested_decorators_in_exit_loop_binding_region_and_seed(has_exit) -> None:
    ir = _build_ir("<S> ::= (<A> | <B>)?\n<A> ::= @A A\n<B> ::= @B B")
    group = ir.productions[0].alternatives[0].operations[0]
    span = group.source_span
    a, b = (branch.operations[0] for branch in group.branches)
    inner = WrapValue("Inner", False, a, b, span)
    outer = WrapValue("Outer", False, inner, a, span)
    value = ParseBranchValue((outer,), 0, span)
    region = ResolvedRegion((BindScalar("Field", value, span),), None, span)
    branch = replace(group.branches[0], operations=(region,), result_index=None)
    loop = RepeatLoop(group.decision, (branch, group.branches[1]), span)
    group = replace(group, exit_operations=(loop,))
    if not has_exit:
        group = replace(group, decision=_without(group.decision, ExitDecision))
    facts = _analyze(_replace_body(ir, group))
    site = IrSite("S", 0, (
        ("operation", 0), ("exit", 0), ("operation", 0), ("branch", 0),
        ("operation", 0), ("region", 0), ("operation", 0), ("value", 0), ("operation", 0),
    ))
    assert facts.wrap_targets == {
        site: {"A"} if has_exit else set(),
        child_site(site, "seed", 0): {"B"} if has_exit else set(),
    }


@pytest.mark.parametrize("depth", [3, 40])
def test_shared_decision_does_not_expand_paths_or_depend_on_budget(depth) -> None:
    # At depth 3 the budget changes the placement form. At 40 there are 2**40 paths.
    ir = _diamonds(depth)
    production, = ir.productions
    alts = tuple(
        replace(a, operations=(ConstructNode(name, a.source_span),))
        for a, name in zip(production.alternatives, ("Left", "Right"), strict=True)
    )
    ir = replace(ir, productions=(replace(production, alternatives=alts),))
    facts = _analyze(ir, 0)
    assert facts.production_constructors == {"S": {"Left", "Right"}}
    assert facts == _analyze(ir, 64)
