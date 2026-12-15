from __future__ import annotations

from dataclasses import FrozenInstanceError, replace
import unittest
from unittest.mock import patch

import parsergen.decision_dag as decision_dag_module
from parsergen.decision_dag import (
    CanonicalDecisionDag,
    CommitAlternative,
    DecisionEdge,
    ExitDecision,
    ImmediateError,
    LookaheadDecision,
    build_decision_dag,
    evaluate_decision,
    validate_decision_dag,
    validate_decision_structure,
)
from parsergen.canonical_select import (
    AlternativeOutcome,
    CanonicalDecisionSource,
    ExitOutcome,
    TokenSetPredicate,
    build_canonical_decision_source,
)
from tests.test_canonical_select import _accepts, _analysis


def _source(grammar: str, k: int = 1) -> CanonicalDecisionSource:
    return build_canonical_decision_source(_analysis(grammar, k), "S")


def _replace_node(dag, node_id: int, node):
    nodes = list(dag.nodes)
    nodes[node_id] = node
    return replace(dag, nodes=tuple(nodes))


def _node_for_word(dag, word: tuple[str, ...]) -> int:
    node_id = dag.root
    while isinstance(dag.nodes[node_id], LookaheadDecision):
        node = dag.nodes[node_id]
        assert isinstance(node, LookaheadDecision)
        token = word[node.offset]
        node_id = next(
            edge.target
            for edge in node.edges
            if token in edge.predicate.token_types
        )
    return node_id


class DecisionDagTests(unittest.TestCase):
    def test_decision_paths_preserve_distinct_facts_for_one_leaf(self) -> None:
        alternative_1 = CommitAlternative(AlternativeOutcome("S", 1))
        alternative_2 = CommitAlternative(AlternativeOutcome("S", 2))
        offset_1 = LookaheadDecision(
            1,
            ("A", "B"),
            (
                DecisionEdge(TokenSetPredicate(("A",)), 0),
                DecisionEdge(TokenSetPredicate(("B",)), 1),
            ),
        )
        root = LookaheadDecision(
            0,
            ("A", "НЕ"),
            (
                DecisionEdge(TokenSetPredicate(("A",)), 0),
                DecisionEdge(TokenSetPredicate(("НЕ",)), 2),
            ),
        )
        dag = CanonicalDecisionDag(
            "S",
            2,
            3,
            (alternative_1, alternative_2, offset_1, root),
            {},
        )

        paths = decision_dag_module.decision_paths(dag)

        self.assertEqual(
            tuple(path.facts for path in paths if path.leaf == alternative_1),
            (
                (
                    decision_dag_module.DecisionPathFact(
                        0,
                        TokenSetPredicate(("A",)),
                    ),
                ),
                (
                    decision_dag_module.DecisionPathFact(
                        0,
                        TokenSetPredicate(("НЕ",)),
                    ),
                    decision_dag_module.DecisionPathFact(
                        1,
                        TokenSetPredicate(("A",)),
                    ),
                ),
            ),
        )

    def test_distinct_successors_commit_through_one_edge_per_target(self) -> None:
        source = _source("<S> ::= <U> | B\n<U> ::= A P | C R | D P", k=2)
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        self.assertEqual(
            tuple(edge.predicate.token_types for edge in root.edges),
            (("A", "C", "D"), ("B",)),
        )
        self.assertEqual(dag.stats["shared_states"], 0)
        first, second = decision_dag_module.decision_paths(dag)
        self.assertEqual(first.facts[0].predicate.token_types, ("A", "C", "D"))
        self.assertEqual(second.facts[0].predicate.token_types, ("B",))
        self.assertEqual(first.leaf, CommitAlternative(AlternativeOutcome("S", 1)))
        self.assertEqual(second.leaf, CommitAlternative(AlternativeOutcome("S", 2)))
        for token in ("A", "C", "D"):
            self.assertEqual(evaluate_decision(dag, (token,)), first.leaf)
        self.assertEqual(build_decision_dag(source), dag)
        self.assertEqual(
            build_decision_dag(replace(source, languages=source.languages[::-1])),
            dag,
        )

    def test_eof_and_token_share_a_single_exit_edge(self) -> None:
        source = build_canonical_decision_source(
            _analysis("<S> ::= <U> | B\n<U> ::= A | ПУСТО"),
            "S",
            exit_alternative=1,
        )
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        self.assertEqual(root.edges[0].predicate.token_types, ("$", "A"))
        validate_decision_structure(dag)
        for token in ("$", "A"):
            self.assertEqual(evaluate_decision(dag, (token,)), ExitDecision(ExitOutcome("S", 1)))
        self.assertEqual(evaluate_decision(dag, ("?",)), ImmediateError(("$", "A", "B")))

    def test_interned_tests_can_still_have_two_distinct_parents(self) -> None:
        source = _source(
            "<S> ::= <U> | <V>\n<U> ::= A P X | B P X | B R\n"
            "<V> ::= A P Y | B P Y | A T",
            k=3,
        )
        dag = build_decision_dag(source)
        tests = [n for n in dag.nodes if isinstance(n, LookaheadDecision)]
        self.assertEqual(len(tests), 4)
        self.assertEqual(dag.stats["shared_states"], 3)
        self.assertEqual(evaluate_decision(dag, ("A", "?")), ImmediateError(("P", "T")))
        self.assertEqual(evaluate_decision(dag, ("B", "?")), ImmediateError(("P", "R")))
        for prefix in ("A", "B"):
            self.assertEqual(
                evaluate_decision(dag, (prefix, "P", "?")), ImmediateError(("X", "Y"))
            )
        # Count the shared X/Y test once, irrespective of target code placement.
        self.assertEqual(len(decision_dag_module.emitted_predicate_token_sets(dag)), 8)

    def test_validator_rejects_parallel_edges_even_when_semantics_match(self) -> None:
        source = _source("#N ::= A | C\n<S> ::= #N | B")
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        split = tuple(
            DecisionEdge(TokenSetPredicate((token,)), _node_for_word(dag, (token,)))
            for token in root.expected
        )
        with self.assertRaisesRegex(ValueError, "duplicate target"):
            validate_decision_dag(source, _replace_node(dag, dag.root, replace(root, edges=split)))

    def test_validator_rejects_noncanonical_order(self) -> None:
        source = _source("<S> ::= A | B")
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        reversed_root = replace(root, edges=root.edges[::-1])
        with self.assertRaisesRegex(ValueError, "order"):
            validate_decision_dag(source, _replace_node(dag, dag.root, reversed_root))

    def test_decision_paths_reject_duplicate_offset_on_one_path(self) -> None:
        leaf = CommitAlternative(AlternativeOutcome("S", 1))
        repeated_offset = LookaheadDecision(
            0,
            ("B",),
            (DecisionEdge(TokenSetPredicate(("B",)), 0),),
        )
        root = LookaheadDecision(
            0,
            ("A",),
            (DecisionEdge(TokenSetPredicate(("A",)), 1),),
        )
        dag = CanonicalDecisionDag("S", 2, 2, (leaf, repeated_offset, root), {})

        with self.assertRaisesRegex(ValueError, "offset.*twice"):
            decision_dag_module.decision_paths(dag)

    def test_reads_second_token_only_for_shared_first_prefix(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)

        dag = build_decision_dag(source)

        self.assertEqual(
            evaluate_decision(dag, ("B",)),
            CommitAlternative(AlternativeOutcome("S", 3)),
        )
        self.assertEqual(
            evaluate_decision(dag, ("A", "X")),
            CommitAlternative(AlternativeOutcome("S", 1)),
        )
        root = dag.nodes[dag.root]
        self.assertIsInstance(root, LookaheadDecision)
        assert isinstance(root, LookaheadDecision)
        self.assertEqual(root.offset, 0)
        self.assertEqual(root.expected, ("A", "B"))

    def test_single_viable_alternative_commits_before_invalid_suffix(self) -> None:
        dag = build_decision_dag(_source("<S> ::= A X | B Y", k=2))

        self.assertEqual(
            evaluate_decision(dag, ("A", "WRONG")),
            CommitAlternative(AlternativeOutcome("S", 1)),
        )

    def test_saturated_follow_prefix_remains_viable_at_lookahead_limit(
        self,
    ) -> None:
        source = build_canonical_decision_source(
            _analysis("<S> ::= <A> Z\n<A> ::= X | Y", k=2),
            "A",
        )

        self.assertFalse(
            _accepts(source, AlternativeOutcome("A", 1), ("X",))
        )
        self.assertTrue(
            _accepts(source, AlternativeOutcome("A", 1), ("X", "Z"))
        )

        dag = build_decision_dag(source)

        self.assertEqual(
            evaluate_decision(dag, ("X", "Z")),
            CommitAlternative(AlternativeOutcome("A", 1)),
        )
        self.assertEqual(
            evaluate_decision(dag, ("Y", "Z")),
            CommitAlternative(AlternativeOutcome("A", 2)),
        )

    def test_exit_and_immediate_error_are_distinct_leaves(self) -> None:
        source = build_canonical_decision_source(
            _analysis("<S> ::= A | ПУСТО"),
            "S",
            exit_alternative=2,
        )
        dag = build_decision_dag(source)

        self.assertEqual(
            evaluate_decision(dag, ("$",)),
            ExitDecision(ExitOutcome("S", 2)),
        )
        error = evaluate_decision(dag, ("WRONG",))
        self.assertEqual(error, ImmediateError(("$", "A")))

    def test_end_never_reads_a_deeper_lookahead_offset(self) -> None:
        source = build_canonical_decision_source(
            _analysis("<S> ::= <A>\n<A> ::= X | ПУСТО", k=3),
            "A",
            exit_alternative=2,
        )

        dag = build_decision_dag(source)

        self.assertEqual(
            evaluate_decision(dag, ("$", "WRONG", "WRONG")),
            ExitDecision(ExitOutcome("A", 2)),
        )

    def test_ambiguous_canonical_outcomes_are_not_resolved_by_order(self) -> None:
        source = _source("<S> ::= A | A")

        with self.assertRaisesRegex(
            ValueError,
            "canonical decision remains ambiguous at lookahead limit",
        ):
            build_decision_dag(source)

    def test_dag_is_immutable_reports_stats_and_validates_source(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)

        self.assertEqual(
            set(dag.stats),
            {"source_states", "dag_states", "shared_states", "max_depth"},
        )
        self.assertEqual(dag.stats["dag_states"], len(dag.nodes))
        validate_decision_dag(source, dag)
        with self.assertRaises(FrozenInstanceError):
            dag.root = 1  # type: ignore[misc]
        with self.assertRaisesRegex(ValueError, "production does not match"):
            validate_decision_dag(source, replace(dag, production="Other"))

    def test_validator_does_not_call_builder_decision_semantics(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)

        with patch(
            "parsergen.decision_dag._DecisionSemantics",
            side_effect=AssertionError("builder semantics must stay unused"),
        ):
            validate_decision_dag(source, dag)

    def test_validator_rejects_wrong_leaf(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)
        leaf = _node_for_word(dag, ("A", "X"))
        corrupted = _replace_node(
            dag,
            leaf,
            CommitAlternative(AlternativeOutcome("S", 2)),
        )

        with self.assertRaises(ValueError):
            validate_decision_dag(source, corrupted)

    def test_structural_validation_rejects_empty_test_but_allows_immediate_error(self) -> None:
        dag = CanonicalDecisionDag("S", 1, 0, (LookaheadDecision(0, (), ()),), {})
        with self.assertRaisesRegex(ValueError, "at least one edge"):
            validate_decision_structure(dag)
        validate_decision_structure(_replace_node(dag, 0, ImmediateError(())))

    def test_structural_validation_rejects_a_probe_after_eof(self) -> None:
        dag = build_decision_dag(_source("<S> ::= A X | A Y | B Z", k=2))
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        a, b = root.edges
        self.assertIsInstance(dag.nodes[a.target], LookaheadDecision)
        for tokens in (("$",), ("$", "A")):
            with self.subTest(tokens=tokens):
                eof = replace(a, predicate=TokenSetPredicate(tokens))
                invalid = replace(root, expected=(*tokens, "B"), edges=(eof, b))
                with self.assertRaisesRegex(ValueError, "EOF edge must target a leaf"):
                    validate_decision_structure(_replace_node(dag, dag.root, invalid))

    def test_validator_rejects_wrong_derivative_target(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        a, b = root.edges
        corrupted_root = replace(
            root,
            edges=(replace(a, target=b.target), replace(b, target=a.target)),
        )
        corrupted = _replace_node(dag, dag.root, corrupted_root)
        validate_decision_structure(corrupted)
        with self.assertRaisesRegex(ValueError, "commits while multiple outcomes remain"):
            validate_decision_dag(source, corrupted)

    def test_validator_rejects_wrong_offset(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)

        with self.assertRaises(ValueError):
            validate_decision_dag(
                source,
                _replace_node(dag, dag.root, replace(root, offset=1)),
            )

    def test_validator_rejects_missing_coverage(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        corrupted_root = replace(
            root,
            expected=("A",),
            edges=tuple(
                edge for edge in root.edges if "B" not in edge.predicate.token_types
            ),
        )

        with self.assertRaises(ValueError):
            validate_decision_dag(
                source,
                _replace_node(dag, dag.root, corrupted_root),
            )

    def test_validator_rejects_overlapping_edge_predicates(self) -> None:
        source = _source("<S> ::= A X | A Y | B Z", k=2)
        dag = build_decision_dag(source)
        root = dag.nodes[dag.root]
        assert isinstance(root, LookaheadDecision)
        corrupted_root = replace(
            root,
            edges=tuple(
                replace(edge, predicate=TokenSetPredicate(("A", "B")))
                if "B" in edge.predicate.token_types
                else edge
                for edge in root.edges
            ),
        )

        with self.assertRaises(ValueError):
            validate_decision_dag(
                source,
                _replace_node(dag, dag.root, corrupted_root),
            )

    def test_validator_rejects_wrong_eof_leaf(self) -> None:
        source = build_canonical_decision_source(
            _analysis("<S> ::= A | ПУСТО"),
            "S",
            exit_alternative=2,
        )
        dag = build_decision_dag(source)
        eof_leaf = _node_for_word(dag, ("$",))
        corrupted = _replace_node(
            dag,
            eof_leaf,
            CommitAlternative(AlternativeOutcome("S", 1)),
        )

        with self.assertRaises(ValueError):
            validate_decision_dag(source, corrupted)


if __name__ == "__main__":
    unittest.main()
