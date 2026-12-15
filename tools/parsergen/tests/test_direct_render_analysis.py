from collections.abc import Mapping
from dataclasses import FrozenInstanceError, fields, is_dataclass, replace

import pytest

import parsergen.direct_render_analysis as execution
from parsergen.analysis import compute_analysis
from parsergen.grammar_parser import parse_grammar
from parsergen.model import Terminal
from parsergen.parser_ir import (
    BranchIr,
    CanonicalDecision,
    ConsumeKnownSymbol,
    DiscardSymbol,
    FoldLeftValue,
    Operation,
    ParseBranchValue,
    ParserIr,
    ProductionIr,
    ResolvedRegion,
    build_parser_ir,
)
from parsergen.resolver import resolve_grammar
from parsergen.decision_dag import (
    CanonicalDecisionDag,
    CommitAlternative,
    DecisionEdge,
    ImmediateError,
    LookaheadDecision,
)
from parsergen.canonical_select import AlternativeOutcome, TokenSetPredicate

from parsergen.direct_render_analysis import plan_execution
from parsergen.recursion_plan import (
    ContinuationLayout,
    ContinuationSlot,
    IrSite,
    RecursiveCallSite,
    ResultFlowFact,
    analyze_recursion_plan,
    child_site,
)


def _build_ir(source: str, *, k: int = 1) -> ParserIr:
    parsed = parse_grammar(source, "direct-test.grammar")
    assert parsed.diagnostics == ()
    assert parsed.grammar is not None
    assert parsed.source_grammar is not None
    assert parsed.lowering is not None
    resolved = resolve_grammar(parsed.grammar)
    assert resolved.diagnostics == ()
    assert resolved.grammar is not None
    analysis = compute_analysis(resolved.grammar, k, ("S",))
    return build_parser_ir(
        parsed.source_grammar,
        parsed.lowering,
        resolved.grammar,
        analysis,
        entrypoint_productions=("S",),
    )


def _assert_contains_no_execution_ir(value: object) -> None:
    assert not isinstance(
        value,
        Operation | BranchIr | ProductionIr | CanonicalDecision,
    )
    if is_dataclass(value):
        for field in fields(value):
            _assert_contains_no_execution_ir(getattr(value, field.name))
    elif isinstance(value, (tuple, frozenset)):
        for item in value:
            _assert_contains_no_execution_ir(item)
    elif isinstance(value, Mapping):
        for key, item in value.items():
            _assert_contains_no_execution_ir(key)
            _assert_contains_no_execution_ir(item)


def test_analysis_uses_stable_ir_sites_and_is_immutable() -> None:
    parser_ir = _build_ir("<S> ::= @Node Value = ITEM")

    first = plan_execution(parser_ir)
    second = plan_execution(parser_ir)

    assert first == second
    assert first.recursion_plan.sequence_liveness[0].site == IrSite("S", 0, ())
    with pytest.raises(FrozenInstanceError):
        first.recursion_plan = first.recursion_plan
    _assert_contains_no_execution_ir(first)


# Mutation caught: leave recursion eligibility in the renderers rather
# than exposing the target-neutral plan built over the same ParserIr.
def test_analysis_exposes_the_shared_recursion_plan() -> None:
    parser_ir = _build_ir("<S> ::= ITEM <S> | STOP")

    analysis = plan_execution(parser_ir)

    assert analysis.recursion_plan == analyze_recursion_plan(
        parser_ir.source_grammar,
        parser_ir,
    )


def test_sequence_liveness_retains_its_result_after_it_is_produced() -> None:
    parser_ir = _build_ir("<S> ::= &Number")

    analysis = plan_execution(parser_ir)
    sequence = analysis.recursion_plan.sequence_liveness[0]
    result_index = parser_ir.productions[0].alternatives[0].result_index

    assert result_index is not None
    assert sequence.live_after[result_index] == frozenset({result_index})


def test_explicit_error_keeps_the_reached_probe_offset() -> None:
    parser_ir = _build_ir("<S> ::= A | B")
    original = parser_ir.productions[0]
    assert original.decision is not None
    dag = CanonicalDecisionDag(
        "S",
        2,
        0,
        (
            LookaheadDecision(
                0,
                ("A", "B"),
                (
                    DecisionEdge(TokenSetPredicate(("A",)), 1),
                    DecisionEdge(TokenSetPredicate(("B",)), 2),
                ),
            ),
            LookaheadDecision(
                1,
                ("$", "D"),
                (
                    DecisionEdge(TokenSetPredicate(("$",)), 4),
                    DecisionEdge(TokenSetPredicate(("D",)), 3),
                ),
            ),
            CommitAlternative(AlternativeOutcome("S", 1)),
            CommitAlternative(AlternativeOutcome("S", 2)),
            ImmediateError(("D",)),
        ),
        {},
    )
    decision = CanonicalDecision(replace(original.decision.source, lookahead=2), dag)
    parser_ir = replace(
        parser_ir,
        lookahead=2,
        productions=(replace(original, decision=decision),),
    )

    analysis = plan_execution(parser_ir)

    plan = analysis.decisions[execution.DecisionSite(IrSite("S", None, ()))]
    assert _follow(plan, decision, "A") == (
        execution.ErrorTarget(1, ("D",)), (0, 1)
    )


@pytest.mark.parametrize(
    ("grammar", "expected"),
    [
        ("<S> ::= ITEM <S> | ПУСТО", "tail_loop"),
        (
            "<S> ::= @Link Value = ITEM Rest = <S> | @End STOP",
            "local_continuation",
        ),
    ],
)
def test_classifies_direct_self_recursion(
    grammar: str,
    expected: str,
) -> None:
    analysis = plan_execution(_build_ir(grammar))

    assert analysis.recursion_plan.sites[0].kind == expected


def test_local_continuation_has_only_live_builder_state() -> None:
    analysis = plan_execution(
        _build_ir("<S> ::= @Link Value = ITEM Rest = <S> | @End STOP")
    )

    assert analysis.recursion_plan.sites[0].site == IrSite(
        "S",
        0,
        (("operation", 2), ("value", 0)),
    )
    assert analysis.recursion_plan.sites[0].layout == ContinuationLayout(
        (
            ContinuationSlot("span_start", 0),
            ContinuationSlot("builder_field", 1),
        )
    )


def test_optional_branch_self_calls_have_path_specific_local_continuations() -> None:
    analysis = plan_execution(
        _build_ir(
            "<S> ::= @Node ("
            "A Item = ITEM Rest = <S> | "
            "B First = ITEM (SEP Rest = <S>)?"
            ")? | @End STOP"
        )
    )

    assert analysis.recursion_plan.sites == (
        RecursiveCallSite(
            IrSite(
                "S",
                0,
                (
                    ("operation", 1),
                    ("branch", 0),
                    ("operation", 2),
                    ("value", 0),
                ),
            ),
            "local_continuation",
            False,
            ContinuationLayout(
                (
                    ContinuationSlot("span_start", 0),
                    ContinuationSlot("builder_field", None, "Item"),
                )
            ),
        ),
        RecursiveCallSite(
            IrSite(
                "S",
                0,
                (
                    ("operation", 1),
                    ("branch", 1),
                    ("operation", 2),
                    ("branch", 0),
                    ("operation", 1),
                    ("value", 0),
                ),
            ),
            "local_continuation",
            False,
            ContinuationLayout(
                (
                    ContinuationSlot("span_start", 0),
                    ContinuationSlot("builder_field", None, "First"),
                )
            ),
        ),
    )


def test_open_constructor_prevents_tail_loop() -> None:
    analysis = plan_execution(
        _build_ir("<S> ::= @Node Value = ITEM <S> | @End STOP")
    )

    assert all(
        site.kind != "tail_loop" for site in analysis.recursion_plan.sites
    )
    assert analysis.recursion_plan.sites[0].kind == "local_continuation"


def test_active_wrap_prevents_tail_loop_and_preserves_its_seed() -> None:
    analysis = plan_execution(
        _build_ir(
            "<S> ::= <Leaf> Next => <S> | @End STOP\n"
            "<Leaf> ::= @Leaf ITEM"
        )
    )

    assert analysis.recursion_plan.sites[0].kind == "local_continuation"
    assert analysis.recursion_plan.sites[0].layout == ContinuationLayout(
        (ContinuationSlot("wrap_seed", 0),)
    )


def test_collection_receiver_prevents_tail_loop_and_preserves_accumulator() -> None:
    analysis = plan_execution(
        _build_ir("<S> ::= @List Items += ITEM <S> | @End STOP")
    )

    assert analysis.recursion_plan.sites[0].kind == "local_continuation"
    assert analysis.recursion_plan.sites[0].layout == ContinuationLayout(
        (
            ContinuationSlot("span_start", 0),
            ContinuationSlot("collection_accumulator", 1),
        )
    )


def test_pending_constructor_freeze_prevents_tail_loop() -> None:
    analysis = plan_execution(
        _build_ir("<S> ::= @Node Value = ITEM <S> | @End STOP")
    )

    assert analysis.recursion_plan.sites[0].layout == ContinuationLayout(
        (
            ContinuationSlot("span_start", 0),
            ContinuationSlot("builder_field", 1),
        )
    )


def test_left_fold_is_not_classified_as_direct_recursion() -> None:
    analysis = plan_execution(
        _build_ir("<S> ::= @Node Left = <S> Right = ITEM | @Leaf ITEM")
    )

    assert analysis.recursion_plan.sites == ()


def test_direct_self_tail_is_transformed_without_classifying_mutual_edges() -> None:
    analysis = plan_execution(
        _build_ir(
            "<S> ::= ITEM <S> | <A>\n"
            "<A> ::= STOP <S> | END"
        )
    )

    assert analysis.recursion_plan.sites == (
        RecursiveCallSite(
            IrSite("S", 0, (("operation", 1),)),
            "tail_loop",
            True,
            None,
        ),
    )


def test_local_self_continuation_remains_safe_inside_a_mutual_component() -> None:
    analysis = plan_execution(
        _build_ir(
            "<S> ::= @Link Value = ITEM Rest = <S> | <A>\n"
            "<A> ::= AGAIN <S> | @End STOP"
        )
    )

    assert analysis.recursion_plan.sites == (
        RecursiveCallSite(
            IrSite("S", 0, (("operation", 2), ("value", 0))),
            "local_continuation",
            False,
            ContinuationLayout(
                (
                    ContinuationSlot("span_start", 0),
                    ContinuationSlot("builder_field", 1),
                )
            ),
        ),
    )


def test_final_direct_self_call_preserves_a_live_prior_result() -> None:
    parser_ir = _build_ir(
        "<S> ::= <A> -= <S> | STOP\n"
        "<A> ::= ITEM"
    )
    production = parser_ir.productions[0]
    alternative = production.alternatives[0]
    parser_ir = replace(
        parser_ir,
        productions=(
            replace(
                production,
                alternatives=(
                    replace(alternative, result_index=0),
                    *production.alternatives[1:],
                ),
            ),
            *parser_ir.productions[1:],
        ),
    )

    analysis = plan_execution(parser_ir)

    sequence = next(
        item
        for item in analysis.recursion_plan.sequence_liveness
        if item.site == IrSite("S", 0, ())
    )
    assert sequence.live_after == (frozenset({0}), frozenset({0}))
    assert analysis.recursion_plan.sites[0].kind == "local_continuation"
    assert analysis.recursion_plan.sites[0].layout == ContinuationLayout(
        (ContinuationSlot("operation_result", 0),)
    )


def test_direct_discarded_self_call_requires_unchanged_result_flow() -> None:
    analysis = plan_execution(
        _build_ir("<S> ::= 'a' -= <S> | @End STOP")
    )

    assert analysis.recursion_plan.result_flow == (
        ResultFlowFact(IrSite("S", 0, (("operation", 1),)), False),
    )
    assert analysis.recursion_plan.sites == ()


SHARED_GRAMMAR = (
    "<S> ::= <U> | <V>\n"
    "<U> ::= A P X | B P X | B R\n"
    "<V> ::= A P Y | B P Y | A T"
)
SPECIALIZED_GRAMMAR = (
    "<S> ::= <Base> Child => <Choice>?\n"
    "<Base> ::= @Base BASE\n"
    "<Choice> ::= @Between (NOT Inverted := Истина)? BETWEEN\n"
    "<Choice> ::= @In (NOT Inverted := Истина)? IN"
)


def _follow(plan, decision, *tokens):
    placement = plan.placements[plan.root_placement]
    offsets = []
    while isinstance(placement, execution.Test):
        node = decision.dag.nodes[placement.node_id]
        offsets.append(node.offset)
        token = tokens[node.offset] if node.offset < len(tokens) else "$"
        next_id = next(
            (
                destination
                for edge, destination in zip(node.edges, placement.next, strict=True)
                if token in edge.predicate.token_types
            ),
            placement.otherwise,
        )
        placement = plan.placements[next_id]
    return placement, tuple(offsets)


@pytest.mark.parametrize("budget, form", [(32, "structured"), (0, "shared_dispatch")])
def test_placement_budget_preserves_lazy_k3_tests_and_errors(budget, form):
    ir = _build_ir(SHARED_GRAMMAR, k=3)
    parser_plan = execution.plan_execution(ir, execution.ExecutionProfile(budget))
    site = execution.DecisionSite(IrSite("S", None, ()))
    plan = parser_plan.decisions[site]
    decision = ir.productions[0].decision
    assert plan.form == form
    assert bool(plan.dispatch_entries) == (form == "shared_dispatch")
    tests = [p for p in plan.placements if isinstance(p, execution.Test)]
    probes = [decision.dag.nodes[p.node_id].offset for p in tests]
    assert probes.count(2) == (2 if budget else 1)
    for tokens, branch in (
        (("A", "P", "X"), 0), (("B", "P", "Y"), 1),
        (("A", "T"), 1), (("B", "R"), 0),
    ):
        target, offsets = _follow(plan, decision, *tokens)
        assert target == execution.BranchTarget(IrSite("S", branch, ()), branch, 0)
        assert offsets == tuple(range(len(tokens)))
    for token, expected in (("A", ("P", "T")), ("B", ("P", "R"))):
        assert _follow(plan, decision, token, "BAD") == (
            execution.ErrorTarget(1, expected), (0, 1),
        )
    assert _follow(plan, decision, "A", "P") == (
        execution.ErrorTarget(2, ("X", "Y")), (0, 1, 2),
    )
    _assert_contains_no_execution_ir(parser_plan)
    with pytest.raises(TypeError):
        parser_plan.decisions[site] = plan


def test_specialized_outcome_is_bound_to_exact_path_before_rendering():
    ir = _build_ir(SPECIALIZED_GRAMMAR, k=2)
    owner = IrSite("S", 0, (("operation", 0),))
    wrapper = ir.productions[0].alternatives[0].operations[0]
    plan = execution.plan_execution(ir).decisions[execution.DecisionSite(owner)]
    for tokens, index in ((("IN",), 2), (("NOT", "IN"), 3)):
        target, _ = _follow(plan, wrapper.decision, *tokens)
        assert target == execution.BranchTarget(
            child_site(owner, "branch", index), index, None
        )
    assert _follow(plan, wrapper.decision)[0] == execution.ExitTarget("keep_seed")


def test_fold_roles_use_the_same_owner_and_distinct_branch_addresses():
    ir = _build_ir("<S> ::= @Node Left = <S> Right = ITEM | @Leaf ITEM | @Other NUM")
    owner = IrSite("S", 0, (("operation", 0),))
    fold = ir.productions[0].alternatives[0].operations[0]
    plans = execution.plan_execution(ir).decisions
    base = plans[execution.DecisionSite(owner, "fold_base")]
    step = plans[execution.DecisionSite(owner, "fold_step")]
    assert _follow(base, fold.base_decision, "NUM")[0].body == child_site(
        owner, "base_branch", 1
    )
    semantic_step = _follow(step, fold.recursive_decision, "ITEM")[0]
    assert semantic_step.body == child_site(owner, "recursive_branch", 0)
    assert semantic_step.update_accumulator
    assert _follow(step, fold.recursive_decision)[0] == execution.ExitTarget("finish_fold")


def test_recognition_only_suffix_does_not_replace_accumulator_with_its_result():
    ir = _build_ir("<S> ::= <S> '+' <T> | <T>\n<T> ::= &NUMBER")
    owner = IrSite("S", 0, (("operation", 0),))
    site = execution.DecisionSite(owner, "fold_step")
    parser_plan = plan_execution(ir)
    step = parser_plan.decisions[site]
    fold = ir.productions[0].alternatives[0].operations[0]
    target, _ = _follow(step, fold.recursive_decision, "+")
    assert target.result_index == 1
    assert not target.update_accumulator
    changed = replace(step, placements=tuple(
        replace(p, update_accumulator=True) if p == target else p
        for p in step.placements
    ))
    with pytest.raises(ValueError):
        execution.verify_execution_plan(
            ir, replace(parser_plan, decisions={**parser_plan.decisions, site: changed})
        )


@pytest.mark.parametrize("suffix", ["", "?"])
@pytest.mark.parametrize("arms, merge", [("NUMBER | WORD", False), ("&NUMBER | &WORD", True)])
def test_group_merges_consistent_branch_results_without_counting_optional_exit(suffix, arms, merge):
    ir = _build_ir(f"<S> ::= ({arms}){suffix}")
    site = execution.DecisionSite(IrSite("S", 0, (("operation", 0),)))
    parser_plan = plan_execution(ir)
    decision = parser_plan.decisions[site]
    assert decision.merge_result is merge
    with pytest.raises(ValueError):
        execution.verify_execution_plan(
            ir, replace(parser_plan, decisions={site: replace(decision, merge_result=not merge)})
        )


@pytest.mark.parametrize("suffix", ["", "?"])
def test_group_cannot_silently_drop_a_result_from_one_branch(suffix):
    ir = _build_ir(f"<S> ::= (A <X> | B){suffix} C\n<X> ::= @X X")
    group = ir.productions[0].alternatives[0].operations[0]
    assert [b.result_index for b in group.branches] == [1, None]
    with pytest.raises(ValueError, match="inconsistent semantic results"):
        plan_execution(ir)


@pytest.mark.parametrize("suffix", ["", "?"])
def test_constructor_side_effects_do_not_require_a_group_result(suffix):
    ir = _build_ir(f"<S> ::= @Node (A Item = &N | B){suffix} C")
    plan = plan_execution(ir)
    site = execution.DecisionSite(IrSite("S", 0, (("operation", 1),)))
    assert not plan.decisions[site].merge_result
    execution.verify_execution_plan(ir, plan)


def test_fold_left_value_requires_an_active_recursive_step():
    ir = _build_ir("<S> ::= @Node Value = ITEM")
    constructor, binding = ir.productions[0].alternatives[0].operations
    bad = _replace_body(
        ir, constructor, replace(binding, value=FoldLeftValue(binding.source_span))
    )
    with pytest.raises(ValueError, match="fold-left value"):
        plan_execution(bad)
    with pytest.raises(ValueError, match="fold-left value"):
        execution.verify_execution_plan(bad, plan_execution(ir))


@pytest.mark.parametrize("nested", [False, True])
def test_fold_base_cannot_read_an_uninitialized_accumulator(nested):
    ir = _build_ir("<S> ::= @Node Left = <S> '+' Right = ITEM | @Leaf Value = ITEM")
    fold = ir.productions[0].alternatives[0].operations[0]
    base, step = fold.base_branches[0], fold.recursive_branches[0]
    constructor, binding = base.operations
    bad_binding = replace(binding, value=step.operations[1].value)
    bad_base = replace(base, operations=(constructor, bad_binding))
    bad_fold = replace(fold, base_branches=(bad_base,))
    if nested:
        # An enclosing step cannot initialize the new fold's accumulator.
        outer = replace(step, operations=(*step.operations, bad_fold))
        bad_fold = replace(fold, recursive_branches=(outer,))
    with pytest.raises(ValueError, match="fold-left value"):
        plan_execution(_replace_body(ir, bad_fold))


def test_fold_left_value_stays_available_in_a_nested_step_operation():
    ir = _build_ir("<S> ::= @Node Left = <S> '+' (Right = ITEM)? | @Leaf Value = ITEM")
    fold = ir.productions[0].alternatives[0].operations[0]
    step = fold.recursive_branches[0]
    optional = step.operations[-1]
    branch = optional.branches[0]
    nested = replace(branch.operations[0], value=step.operations[1].value)
    optional = replace(optional, branches=(replace(branch, operations=(nested,)),))
    step = replace(step, operations=(*step.operations[:-1], optional))
    ir = _replace_body(ir, replace(fold, recursive_branches=(step,)))
    execution.verify_execution_plan(ir, plan_execution(ir))


@pytest.mark.parametrize("corruption", ["body", "result", "offset", "transition"])
def test_verifier_rejects_misbound_plan(corruption):
    ir = _build_ir(SHARED_GRAMMAR, k=3)
    parser_plan = execution.plan_execution(ir)
    site = execution.DecisionSite(IrSite("S", None, ()))
    plan = parser_plan.decisions[site]
    placements = list(plan.placements)
    for index, target in enumerate(placements):
        if corruption == "body" and isinstance(target, execution.BranchTarget):
            placements[index] = replace(target, body=IrSite("S", 1 - target.index, ()))
            break
        if corruption == "result" and isinstance(target, execution.BranchTarget):
            placements[index] = replace(target, result_index=None)
            break
        if corruption == "offset" and isinstance(target, execution.ErrorTarget):
            placements[index] = replace(target, probe_offset=99)
            break
        if corruption == "transition" and isinstance(target, execution.Test):
            placements[index] = replace(target, next=target.next[::-1])
            break
    changed = replace(plan, placements=tuple(placements))
    with pytest.raises(ValueError):
        execution.verify_execution_plan(
            ir, replace(parser_plan, decisions={**parser_plan.decisions, site: changed})
        )


def _diamonds(depth: int):
    """Two parity states per level, two outgoing edges and 2**depth paths."""
    ir = _build_ir("<S> ::= A | B")
    production = ir.productions[0]
    nodes = [CommitAlternative(AlternativeOutcome("S", i)) for i in (1, 2)]
    left, right = 0, 1
    for offset in reversed(range(depth)):
        for a, b in ((left, right), (right, left)):
            nodes.append(LookaheadDecision(
                offset,
                ("A", "B"),
                (
                    DecisionEdge(TokenSetPredicate(("A",)), a),
                    DecisionEdge(TokenSetPredicate(("B",)), b),
                ),
            ))
            if offset == 0:
                break
        left, right = len(nodes) - 2, len(nodes) - 1
    dag = CanonicalDecisionDag("S", depth, len(nodes) - 1, tuple(nodes), {})
    decision = CanonicalDecision(replace(production.decision.source, lookahead=depth), dag)
    return replace(ir, lookahead=depth, productions=(replace(production, decision=decision),))


def test_long_chain_of_shared_tests_has_linear_placement_and_verification():
    depth = 40
    ir = _diamonds(depth)
    plan = plan_execution(ir)
    decision = ir.productions[0].decision
    site = execution.DecisionSite(IrSite("S", None, ()))
    placement = plan.decisions[site]
    assert placement.form == "shared_dispatch"
    assert len(placement.placements) <= 2 * len(decision.dag.nodes)
    assert _follow(placement, decision, *("A" * depth))[0].index == 0
    assert _follow(placement, decision, *("B" + "A" * (depth - 1)))[0].index == 1
    execution.verify_execution_plan(ir, plan)
    changed = replace(placement, dispatch_entries=placement.dispatch_entries[::-1])
    with pytest.raises(ValueError):
        execution.verify_execution_plan(ir, replace(plan, decisions={site: changed}))


def test_duplication_budget_includes_actions_on_optional_exit():
    ir = _build_ir("<S> ::= @Node Value = (A &X | B &Y)? (A Z | B W)", k=2)
    site = execution.DecisionSite(IrSite("S", 0, (("operation", 1),)))
    optional = ir.productions[0].alternatives[0].operations[1]
    plan = plan_execution(ir, execution.ExecutionProfile(1)).decisions[site]
    assert plan.form == "shared_dispatch"
    assert [plan.placements[i] for i in plan.dispatch_entries] == [
        execution.ExitTarget("optional_exit")
    ]
    for tokens in (("A", "Z"), ("B", "W")):
        assert _follow(plan, optional.decision, *tokens)[0] == execution.ExitTarget("optional_exit")


@pytest.mark.parametrize("problem", ["missing", "duplicate", "generic", "wrong_outcome"])
def test_invalid_specializations_do_not_fall_back_to_ordered_matching(problem):
    ir = _build_ir(SPECIALIZED_GRAMMAR, k=2)
    production = ir.productions[0]
    alternative = production.alternatives[0]
    wrapper = alternative.operations[0]
    first, *rest = wrapper.branches
    bad = {
        "missing": tuple(rest),
        "duplicate": (first, first, *rest),
        "generic": (replace(first, path_facts=None), *rest),
        "wrong_outcome": (replace(first, outcome=rest[-1].outcome), *rest),
    }[problem]
    alternative = replace(alternative, operations=(replace(wrapper, branches=bad),))
    production = replace(production, alternatives=(alternative,))
    with pytest.raises(ValueError):
        plan_execution(replace(ir, productions=(production, *ir.productions[1:])))


def test_verifier_rejects_a_plan_for_a_different_duplication_budget():
    ir = _build_ir(SHARED_GRAMMAR, k=3)
    plan = plan_execution(ir)
    with pytest.raises(ValueError):
        execution.verify_execution_plan(ir, replace(plan, profile=execution.ExecutionProfile(0)))


@pytest.mark.parametrize(("budget", "claim"), [(0, True), (100, False)])
def test_verifier_checks_expansion_independently_of_planner(monkeypatch, budget, claim):
    ir = _build_ir(SHARED_GRAMMAR, k=3)
    monkeypatch.setattr("parsergen.decision_execution._fits_budget", lambda *_: claim)
    with pytest.raises(ValueError, match="expected (shared|structured) decision"):
        plan_execution(ir, execution.ExecutionProfile(budget))


def test_checker_rejects_overlapping_predicates_even_with_a_supplied_plan():
    ir = _diamonds(2)
    plan = plan_execution(ir)
    production = ir.productions[0]
    decision = production.decision
    dag = decision.dag
    root = dag.nodes[dag.root]
    a, b = root.edges
    overlap = replace(a, predicate=TokenSetPredicate(("A", "B")))
    nodes = (*dag.nodes[:-1], replace(root, edges=(overlap, b)))
    decision = replace(decision, dag=replace(dag, nodes=nodes))
    invalid = replace(ir, productions=(replace(production, decision=decision),))
    with pytest.raises(ValueError, match="overlap"):
        plan_execution(invalid)
    with pytest.raises(ValueError, match="overlap"):
        execution.verify_execution_plan(invalid, plan)


def test_deep_decision_uses_verified_forward_entries_even_for_unshared_arms():
    ir = _build_ir("<S> ::= A X | A Y | B", k=2)
    site = execution.DecisionSite(IrSite("S", None, ()))
    profile = execution.ExecutionProfile(max_inline_probe_depth=1)
    plan = plan_execution(ir, profile)
    placed = plan.decisions[site]
    assert placed.form == "flat_dispatch"
    assert len(placed.dispatch_entries) == 4
    execution.verify_execution_plan(ir, plan)
    wrong = replace(placed, dispatch_entries=placed.dispatch_entries[1:])
    with pytest.raises(ValueError, match="dispatch entries"):
        execution.verify_execution_plan(ir, replace(plan, decisions={site: wrong}))


def test_repeated_probe_in_a_malformed_dag_is_rejected():
    ir = _diamonds(2)
    production = ir.productions[0]
    decision = production.decision
    nodes = tuple(
        replace(node, offset=0) if isinstance(node, LookaheadDecision) else node
        for node in decision.dag.nodes
    )
    decision = replace(decision, dag=replace(decision.dag, nodes=nodes))
    with pytest.raises(ValueError):
        plan_execution(replace(ir, productions=(replace(production, decision=decision),)))


@pytest.mark.parametrize("invalid", ["production", "decision_depth", "parser_depth"])
def test_plan_rejects_inconsistent_decision_identity_and_lookahead(invalid):
    ir = _build_ir(SHARED_GRAMMAR, k=3)
    production = ir.productions[0]
    decision = production.decision
    dag = decision.dag
    if invalid == "parser_depth":
        ir = replace(ir, lookahead=2)
    elif invalid == "decision_depth":
        dag = replace(dag, lookahead=2)
    else:
        dag = replace(dag, production="V")
    production = replace(production, decision=replace(decision, dag=dag))
    with pytest.raises(ValueError):
        plan_execution(replace(ir, productions=(production, *ir.productions[1:])))


def _replace_body(ir, *operations):
    production = ir.productions[0]
    first = replace(production.alternatives[0], operations=operations)
    production = replace(production, alternatives=(first, *production.alternatives[1:]))
    return replace(ir, productions=(production, *ir.productions[1:]))


@pytest.mark.parametrize("change", ["swap_paths", "skip_token", "unknown_call"])
def test_known_consumption_requires_proof_at_the_current_cursor(change):
    ir = _build_ir(SPECIALIZED_GRAMMAR, k=2)
    wrapper = ir.productions[0].alternatives[0].operations[0]
    a, b, direct, inverted = wrapper.branches
    if change == "swap_paths":
        direct, inverted = (
            replace(direct, path_facts=inverted.path_facts),
            replace(inverted, path_facts=direct.path_facts),
        )
    elif change == "skip_token":
        # Drop the region that consumes NOT. The following IN now lacks proof.
        constructor, _, consume = inverted.operations
        inverted = replace(inverted, operations=(constructor, consume))
    else:
        # The seed calls Base, whose cursor movement is not known locally.
        direct = replace(direct, operations=(wrapper.seed, *direct.operations))
    bad = _replace_body(ir, replace(wrapper, branches=(a, b, direct, inverted)))
    with pytest.raises(ValueError, match="ConsumeKnownSymbol"):
        plan_execution(bad)
    with pytest.raises(ValueError):
        execution.verify_execution_plan(bad, plan_execution(ir))


@pytest.mark.parametrize("change", ["narrow", "wrong_symbol", "no_capture"])
def test_known_bound_value_must_cover_every_token_and_match_the_symbol(change):
    ir = _build_ir(
        "#Name ::= A | B\n"
        "<S> ::= <Base> Child => <Choice>?\n"
        "<Base> ::= @Base BASE\n"
        "<Choice> ::= @Target Type = #Name | @Other C"
    )
    wrapper = ir.productions[0].alternatives[0].operations[0]
    first, other = wrapper.branches
    assert first.path_facts is None
    constructor, binding = first.operations
    assert binding.value.proven_token_types == ("A", "B")
    bad = {
        "narrow": replace(binding.value, proven_token_types=("A",)),
        "wrong_symbol": replace(binding.value, symbol=other.operations[-1].symbol),
        "no_capture": replace(binding.value, capture_value=False),
    }[change]
    first = replace(first, operations=(constructor, replace(binding, value=bad)))
    malformed = _replace_body(ir, replace(wrapper, branches=(first, other)))
    with pytest.raises(ValueError):
        plan_execution(malformed)
    with pytest.raises(ValueError):
        execution.verify_execution_plan(malformed, plan_execution(ir))


def test_an_unconditional_production_requires_exactly_one_alternative():
    ir = _build_ir("<S> ::= @Good YES | @Bad NO")
    plan = replace(plan_execution(ir), decisions={})
    malformed = replace(ir, productions=(replace(ir.productions[0], decision=None),))
    with pytest.raises(ValueError, match="exactly one alternative"):
        plan_execution(malformed)
    with pytest.raises(ValueError, match="exactly one alternative"):
        execution.verify_execution_plan(malformed, plan)


def test_unconditional_known_consume_cannot_supplant_a_check():
    ir = _build_ir("<S> ::= ITEM")
    parse = ir.productions[0].alternatives[0].operations[0]
    known = ConsumeKnownSymbol(parse.symbol, True, ("ITEM",), parse.source_span)
    with pytest.raises(ValueError, match="ConsumeKnownSymbol"):
        plan_execution(_replace_body(ir, known))


@pytest.mark.parametrize("budget", [0, 32])
def test_common_body_needs_proof_on_both_short_and_long_paths(budget):
    ir = _build_ir(
        "#Start ::= A | B\n"
        "<S> ::= <U> | <V>\n"
        "<U> ::= #Start P?\n"
        "<V> ::= A Q",
        k=2,
    )
    parse = ir.productions[1].alternatives[0].operations[0]
    first = ConsumeKnownSymbol(parse.symbol, True, ("A", "B"), parse.source_span)
    profile = execution.ExecutionProfile(budget)
    # S selects U after either A P / A EOF or just B.
    plan_execution(_replace_body(ir, first), profile)
    for insufficient in (("A",), ("B",)):
        with pytest.raises(ValueError, match="ConsumeKnownSymbol"):
            plan_execution(_replace_body(ir, replace(first, proven_token_types=insufficient)), profile)
    second = ConsumeKnownSymbol(
        Terminal("P", parse.source_span), False, ("P",), parse.source_span
    )
    with pytest.raises(ValueError, match="ConsumeKnownSymbol"):
        plan_execution(_replace_body(ir, first, second), profile)


def test_wrap_optional_requires_a_child_result_in_each_committing_branch():
    ir = _build_ir(
        "<S> ::= <Base> Child => <Choice>?\n"
        "<Base> ::= @Base BASE\n"
        "<Choice> ::= @Node A | B"
    )
    with pytest.raises(ValueError, match="returned-child decorator branch has no value"):
        plan_execution(ir)


@pytest.mark.parametrize("nested", ["branch", "region", "bound_value"])
def test_result_index_cannot_address_a_discarded_operation(nested):
    if nested == "bound_value":
        ir = _build_ir("<S> ::= @Node Item = &N")
        constructor, binding = ir.productions[0].alternatives[0].operations
        value = binding.value
        discard = DiscardSymbol(value.symbol, value.source_span)
        branch = ParseBranchValue((discard,), 0, value.source_span)
        malformed = _replace_body(ir, constructor, replace(binding, value=branch))
    else:
        ir = _build_ir("<S> ::= (&N | &M)")
        dispatch = ir.productions[0].alternatives[0].operations[0]
        first, second = dispatch.branches
        parse = first.operations[0]
        op = DiscardSymbol(parse.symbol, parse.source_span)
        if nested == "region":
            op = ResolvedRegion((op,), 0, parse.source_span)
        first = replace(first, operations=(op,))
        malformed = _replace_body(ir, replace(dispatch, branches=(first, second)))
    with pytest.raises(ValueError, match="result unavailable"):
        plan_execution(malformed)
    with pytest.raises(ValueError):
        execution.verify_execution_plan(malformed, plan_execution(ir))
