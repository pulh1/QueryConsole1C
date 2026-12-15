from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TypeAlias

from .canonical_select import (
    AlternativeOutcome,
    CanonicalDecisionSource,
    CanonicalOutcome,
    ExitOutcome,
    SymbolicLanguage,
    TokenSetPredicate,
)


@dataclass(frozen=True, slots=True)
class CommitAlternative:
    outcome: AlternativeOutcome


@dataclass(frozen=True, slots=True)
class ExitDecision:
    outcome: ExitOutcome


@dataclass(frozen=True, slots=True)
class ImmediateError:
    expected: tuple[str, ...]


DecisionLeaf: TypeAlias = CommitAlternative | ExitDecision | ImmediateError


@dataclass(frozen=True, slots=True)
class DecisionEdge:
    predicate: TokenSetPredicate
    target: int


@dataclass(frozen=True, slots=True)
class LookaheadDecision:
    offset: int
    expected: tuple[str, ...]
    edges: tuple[DecisionEdge, ...]


DecisionNode: TypeAlias = DecisionLeaf | LookaheadDecision


@dataclass(frozen=True, slots=True)
class CanonicalDecisionDag:
    production: str
    lookahead: int
    root: int
    nodes: tuple[DecisionNode, ...]
    stats: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class DecisionPathFact:
    offset: int
    predicate: TokenSetPredicate


@dataclass(frozen=True, slots=True)
class DecisionPath:
    leaf: DecisionLeaf
    facts: tuple[DecisionPathFact, ...]


@dataclass(frozen=True, slots=True)
class _BuildState:
    offset: int
    remaining: int
    residuals: tuple[tuple[CanonicalOutcome, frozenset[int]], ...]


def _outcome_key(outcome: CanonicalOutcome) -> tuple[str, int, int]:
    return (
        outcome.production,
        outcome.alternative,
        1 if isinstance(outcome, ExitOutcome) else 0,
    )


def _leaf_for_outcome(outcome: CanonicalOutcome) -> DecisionLeaf:
    if isinstance(outcome, ExitOutcome):
        return ExitDecision(outcome)
    return CommitAlternative(outcome)


class _DecisionSemantics:
    def __init__(self, source: CanonicalDecisionSource) -> None:
        self.source = source
        self.languages = {
            item.outcome: item.language for item in source.languages
        }
        self._viability: dict[
            tuple[CanonicalOutcome, frozenset[int], int],
            bool,
        ] = {}

    def initial_state(self) -> _BuildState:
        return _BuildState(
            0,
            self.source.lookahead,
            tuple(
                sorted(
                    (
                        (item.outcome, frozenset({item.language.root}))
                        for item in self.source.languages
                    ),
                    key=lambda item: _outcome_key(item[0]),
                )
            ),
        )

    def derivative(
        self,
        language: SymbolicLanguage,
        residual: frozenset[int],
        token: str,
    ) -> frozenset[int]:
        return frozenset(
            edge.target
            for state in residual
            for edge in language.nodes[state].edges
            if token in edge.predicate.token_types
        )

    def can_accept(
        self,
        outcome: CanonicalOutcome,
        residual: frozenset[int],
        remaining: int,
    ) -> bool:
        key = (outcome, residual, remaining)
        cached = self._viability.get(key)
        if cached is not None:
            return cached
        language = self.languages[outcome]
        if any(language.nodes[state].accepting for state in residual):
            self._viability[key] = True
            return True
        if remaining <= 0:
            self._viability[key] = False
            return False
        reachable = frozenset(
            edge.target
            for state in residual
            for edge in language.nodes[state].edges
        )
        result = bool(reachable) and self.can_accept(
            outcome,
            reachable,
            remaining - 1,
        )
        self._viability[key] = result
        return result

    def normalize(self, state: _BuildState) -> _BuildState:
        return _BuildState(
            state.offset,
            state.remaining,
            tuple(
                (outcome, residual)
                for outcome, residual in state.residuals
                if self.can_accept(outcome, residual, state.remaining)
            ),
        )

    def expected_tokens(self, state: _BuildState) -> tuple[str, ...]:
        tokens = {
            token
            for outcome, residual in state.residuals
            for node in residual
            for edge in self.languages[outcome].nodes[node].edges
            for token in edge.predicate.token_types
        }
        return tuple(sorted(tokens))

    def successor(self, state: _BuildState, token: str) -> _BuildState:
        return _BuildState(
            state.offset + 1,
            state.remaining - 1,
            tuple(
                (
                    outcome,
                    self.derivative(self.languages[outcome], residual, token),
                )
                for outcome, residual in state.residuals
            ),
        )

    def end_outcomes(
        self,
        state: _BuildState,
    ) -> tuple[CanonicalOutcome, ...]:
        accepting = []
        for outcome, residual in state.residuals:
            derivative = self.derivative(
                self.languages[outcome],
                residual,
                "$",
            )
            if any(
                self.languages[outcome].nodes[node].accepting
                for node in derivative
            ):
                accepting.append(outcome)
        return tuple(accepting)


class _DagBuilder:
    def __init__(self, source: CanonicalDecisionSource) -> None:
        self.source = source
        self.semantics = _DecisionSemantics(source)
        self.nodes: list[DecisionNode] = []
        self.node_index: dict[DecisionNode, int] = {}
        self.state_nodes: dict[_BuildState, int] = {}

    def intern(self, node: DecisionNode) -> int:
        existing = self.node_index.get(node)
        if existing is not None:
            return existing
        position = len(self.nodes)
        self.nodes.append(node)
        self.node_index[node] = position
        return position

    def build_state(self, raw_state: _BuildState) -> int:
        state = self.semantics.normalize(raw_state)
        cached = self.state_nodes.get(state)
        if cached is not None:
            return cached
        viable = tuple(outcome for outcome, _ in state.residuals)
        if not viable:
            target = self.intern(ImmediateError(()))
        elif len(viable) == 1:
            target = self.intern(_leaf_for_outcome(viable[0]))
        elif state.remaining <= 0:
            raise ValueError(
                "canonical decision remains ambiguous at lookahead limit"
            )
        else:
            expected = self.semantics.expected_tokens(state)
            # Sorted tokens establish the order of first occurrence for both
            # groupings. Equal derivatives need only one recursive build.
            grouped: dict[
                _BuildState | tuple[CanonicalOutcome, ...], list[str]
            ] = defaultdict(list)
            for token in expected:
                if token == "$":
                    successor = self.semantics.end_outcomes(state)
                else:
                    successor = self.semantics.normalize(
                        self.semantics.successor(state, token)
                    )
                grouped[successor].append(token)

            # Distinct residuals (including EOF) can intern to the same child.
            # Merge those predicates before the parent itself is interned.
            by_child: dict[int, list[str]] = defaultdict(list)
            for successor, tokens in grouped.items():
                if isinstance(successor, tuple):
                    if len(successor) > 1:
                        raise ValueError(
                            "canonical decision remains ambiguous at lookahead limit"
                        )
                    child = self.intern(
                        _leaf_for_outcome(successor[0])
                        if successor
                        else ImmediateError(expected)
                    )
                else:
                    child = self.build_state(successor)
                by_child[child].extend(tokens)
            edges = tuple(
                DecisionEdge(TokenSetPredicate(tuple(sorted(tokens))), child)
                for child, tokens in by_child.items()
            )
            target = self.intern(
                LookaheadDecision(
                    state.offset,
                    expected,
                    edges,
                )
            )
        self.state_nodes[state] = target
        return target


def _validate_source(source: CanonicalDecisionSource) -> None:
    if source.lookahead < 1:
        raise ValueError("lookahead must be at least 1")
    outcomes = tuple(item.outcome for item in source.languages)
    if len(set(outcomes)) != len(outcomes):
        raise ValueError("canonical decision outcomes must be unique")
    for item in source.languages:
        language = item.language
        if not 0 <= language.root < len(language.nodes):
            raise ValueError("symbolic language root is out of range")
        if any(
            not 0 <= edge.target < len(language.nodes)
            for node in language.nodes
            for edge in node.edges
        ):
            raise ValueError("symbolic language edge is out of range")


def build_decision_dag(
    source: CanonicalDecisionSource,
) -> CanonicalDecisionDag:
    _validate_source(source)
    builder = _DagBuilder(source)
    root = builder.build_state(builder.semantics.initial_state())
    incoming = Counter(
        edge.target
        for node in builder.nodes
        if isinstance(node, LookaheadDecision)
        for edge in node.edges
    )
    nodes = tuple(builder.nodes)
    stats = MappingProxyType({
        "source_states": sum(
            len(item.language.nodes) for item in source.languages
        ),
        "dag_states": len(nodes),
        "shared_states": sum(count > 1 for count in incoming.values()),
        "max_depth": max(
            (
                node.offset + 1
                for node in nodes
                if isinstance(node, LookaheadDecision)
            ),
            default=0,
        ),
    })
    dag = CanonicalDecisionDag(
        source.production,
        source.lookahead,
        root,
        nodes,
        stats,
    )
    validate_decision_dag(source, dag)
    return dag


def evaluate_decision(
    dag: CanonicalDecisionDag,
    lookahead: tuple[str, ...],
) -> DecisionLeaf:
    node = dag.nodes[dag.root]
    while isinstance(node, LookaheadDecision):
        if node.offset >= len(lookahead):
            return ImmediateError(node.expected)
        token = lookahead[node.offset]
        target = next(
            (
                edge.target
                for edge in node.edges
                if token in edge.predicate.token_types
            ),
            None,
        )
        if target is None:
            return ImmediateError(node.expected)
        node = dag.nodes[target]
    return node


def decision_paths(
    dag: CanonicalDecisionDag,
) -> tuple[DecisionPath, ...]:
    result: list[DecisionPath] = []

    def visit(
        node_index: int,
        facts: tuple[DecisionPathFact, ...],
    ) -> None:
        node = dag.nodes[node_index]
        if not isinstance(node, LookaheadDecision):
            result.append(DecisionPath(node, facts))
            return
        if any(fact.offset == node.offset for fact in facts):
            raise ValueError("decision path reads one offset twice")
        for edge in node.edges:
            visit(
                edge.target,
                (*facts, DecisionPathFact(node.offset, edge.predicate)),
            )

    visit(dag.root, ())
    return tuple(result)


def emitted_predicate_token_sets(
    dag: CanonicalDecisionDag,
) -> tuple[tuple[str, ...], ...]:
    """Count each DAG predicate once, independently of target code layout."""
    return tuple(
        edge.predicate.token_types
        for node in dag.nodes
        if isinstance(node, LookaheadDecision)
        for edge in node.edges
    )


def aggregate_decision_dag_metrics(
    dags: Iterable[CanonicalDecisionDag],
) -> dict[str, int]:
    unique: dict[int, CanonicalDecisionDag] = {}
    for dag in dags:
        unique.setdefault(id(dag), dag)
    values = tuple(unique.values())
    return {
        "source_states": sum(
            dag.stats["source_states"] for dag in values
        ),
        "dag_states": sum(dag.stats["dag_states"] for dag in values),
        "shared_states": sum(
            dag.stats["shared_states"] for dag in values
        ),
        "max_depth": max(
            (dag.stats["max_depth"] for dag in values),
            default=0,
        ),
        "decision_regions": len(values),
        "emitted_predicates": sum(
            len(emitted_predicate_token_sets(dag)) for dag in values
        ),
    }


@dataclass(frozen=True, slots=True)
class _VerifyState:
    offset: int
    remaining: int
    residuals: tuple[tuple[int, frozenset[int]], ...]


def _verifier_leaf(outcome: CanonicalOutcome) -> DecisionLeaf:
    if isinstance(outcome, ExitOutcome):
        return ExitDecision(outcome)
    return CommitAlternative(outcome)


def _verifier_derivative(
    language: SymbolicLanguage,
    residual: frozenset[int],
    token: str,
) -> frozenset[int]:
    targets: set[int] = set()
    for node_id in residual:
        for edge in language.nodes[node_id].edges:
            if token in edge.predicate.token_types:
                targets.add(edge.target)
    return frozenset(targets)


def _verifier_can_finish(
    language: SymbolicLanguage,
    residual: frozenset[int],
    remaining: int,
) -> bool:
    frontier = set(residual)
    for depth in range(remaining + 1):
        if any(language.nodes[node_id].accepting for node_id in frontier):
            return True
        if depth == remaining:
            break
        frontier = {
            edge.target
            for node_id in frontier
            for edge in language.nodes[node_id].edges
        }
        if not frontier:
            return False
    return False


def _normalize_verify_state(
    source: CanonicalDecisionSource,
    state: _VerifyState,
) -> _VerifyState:
    return _VerifyState(
        state.offset,
        state.remaining,
        tuple(
            (language_id, residual)
            for language_id, residual in state.residuals
            if _verifier_can_finish(
                source.languages[language_id].language,
                residual,
                state.remaining,
            )
        ),
    )


def _verifier_expected_tokens(
    source: CanonicalDecisionSource,
    state: _VerifyState,
) -> tuple[str, ...]:
    tokens: set[str] = set()
    for language_id, residual in state.residuals:
        language = source.languages[language_id].language
        for node_id in residual:
            for edge in language.nodes[node_id].edges:
                tokens.update(edge.predicate.token_types)
    return tuple(sorted(tokens))


def _verifier_successor(
    source: CanonicalDecisionSource,
    state: _VerifyState,
    token: str,
) -> _VerifyState:
    return _VerifyState(
        state.offset + 1,
        state.remaining - 1,
        tuple(
            (
                language_id,
                _verifier_derivative(
                    source.languages[language_id].language,
                    residual,
                    token,
                ),
            )
            for language_id, residual in state.residuals
        ),
    )


def _verifier_eof_outcomes(
    source: CanonicalDecisionSource,
    state: _VerifyState,
) -> tuple[CanonicalOutcome, ...]:
    outcomes: list[CanonicalOutcome] = []
    for language_id, residual in state.residuals:
        item = source.languages[language_id]
        derivative = _verifier_derivative(item.language, residual, "$")
        if any(item.language.nodes[node_id].accepting for node_id in derivative):
            outcomes.append(item.outcome)
    return tuple(outcomes)


def _validated_targets(
    node: LookaheadDecision,
    nodes: tuple[DecisionNode, ...],
) -> dict[str, int]:
    if not node.edges:
        raise ValueError("DAG lookahead test must have at least one edge")
    targets: dict[str, int] = {}
    children: set[int] = set()
    previous: str | None = None
    for edge in node.edges:
        if not 0 <= edge.target < len(nodes):
            raise ValueError("DAG edge is out of range")
        if edge.target in children:
            raise ValueError("DAG edges have a duplicate target")
        children.add(edge.target)
        tokens = edge.predicate.token_types
        if not tokens or tuple(sorted(set(tokens))) != tokens:
            raise ValueError("DAG edge predicate must be sorted, unique, and non-empty")
        for token in tokens:
            if token == "$" and isinstance(nodes[edge.target], LookaheadDecision):
                raise ValueError("DAG EOF edge must target a leaf")
            if token in targets:
                raise ValueError("DAG edge predicates overlap")
            targets[token] = edge.target
        if previous is not None and previous >= tokens[0]:
            raise ValueError("DAG edges are not in canonical order")
        previous = tokens[0]
    if tuple(sorted(targets)) != node.expected:
        raise ValueError("DAG edge predicates do not cover expected tokens")
    return targets


def validate_decision_structure(dag: CanonicalDecisionDag) -> dict[int, dict[str, int]]:
    """Validate canonical edges, including those in a supplied Parser IR."""
    if not 0 <= dag.root < len(dag.nodes):
        raise ValueError("DAG root is out of range")
    return {
        node_id: _validated_targets(node, dag.nodes)
        for node_id, node in enumerate(dag.nodes)
        if isinstance(node, LookaheadDecision)
    }


def validate_decision_dag(
    source: CanonicalDecisionSource,
    dag: CanonicalDecisionDag,
) -> None:
    _validate_source(source)
    if dag.production != source.production:
        raise ValueError("DAG production does not match decision source")
    if dag.lookahead != source.lookahead:
        raise ValueError("DAG lookahead does not match decision source")
    # Verify structure once even if several source states reach a shared test.
    transitions = validate_decision_structure(dag)

    initial = _VerifyState(
        0,
        source.lookahead,
        tuple(
            (language_id, frozenset({item.language.root}))
            for language_id, item in enumerate(source.languages)
        ),
    )
    checked: set[tuple[_VerifyState, int]] = set()

    def visit(raw_state: _VerifyState, node_id: int) -> None:
        state = _normalize_verify_state(source, raw_state)
        key = (state, node_id)
        if key in checked:
            return
        checked.add(key)
        node = dag.nodes[node_id]
        viable = tuple(
            source.languages[language_id].outcome
            for language_id, _ in state.residuals
        )
        if not viable:
            if node != ImmediateError(()):
                raise ValueError("DAG must reject a state without outcomes")
            return
        if len(viable) == 1:
            if node != _verifier_leaf(viable[0]):
                raise ValueError("DAG singleton outcome does not match source")
            return
        if state.remaining <= 0:
            raise ValueError(
                "canonical decision remains ambiguous at lookahead limit"
            )
        if not isinstance(node, LookaheadDecision):
            raise ValueError("DAG commits while multiple outcomes remain")
        if node.offset != state.offset:
            raise ValueError("DAG lookahead offset does not match source")
        expected = _verifier_expected_tokens(source, state)
        if node.expected != expected:
            raise ValueError("DAG expected tokens do not match source")
        targets = transitions[node_id]
        for token in expected:
            target = targets[token]
            if token == "$":
                outcomes = _verifier_eof_outcomes(source, state)
                if len(outcomes) > 1:
                    raise ValueError(
                        "canonical decision remains ambiguous at lookahead limit"
                    )
                expected_leaf: DecisionLeaf = (
                    _verifier_leaf(outcomes[0])
                    if outcomes
                    else ImmediateError(expected)
                )
                if dag.nodes[target] != expected_leaf:
                    raise ValueError("DAG EOF outcome does not match source")
            else:
                visit(_verifier_successor(source, state, token), target)

    visit(initial, dag.root)
