"""Bind a canonical decision once and place its tests and continuations."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol, TypeAlias

from .canonical_select import AlternativeOutcome
from .decision_dag import (
    CommitAlternative,
    DecisionPathFact,
    ExitDecision,
    ImmediateError,
    LookaheadDecision,
)
from .parser_ir import CanonicalDecision
from .recursion_plan import IrSite


@dataclass(frozen=True, slots=True)
class ExecutionProfile:
    """Bound both duplication cost and inlined probe depth per production."""

    duplication_budget: int = 32
    max_inline_probe_depth: int = 80

    def __post_init__(self) -> None:
        if self.duplication_budget < 0:
            raise ValueError("duplication budget must be non-negative")
        if self.max_inline_probe_depth < 1:
            raise ValueError("inline probe depth must be positive")


@dataclass(frozen=True, slots=True)
class DecisionSite:
    owner: IrSite
    phase: Literal["main", "fold_base", "fold_step"] = "main"


@dataclass(frozen=True, slots=True)
class BranchTarget:
    body: IrSite
    index: int
    result_index: int | None
    # A recognition-only suffix can have a transparent result of its own.
    # Only a constructor in a fold step replaces the current accumulator.
    update_accumulator: bool = False


@dataclass(frozen=True, slots=True)
class ExitTarget:
    action: Literal["break", "optional_exit", "keep_seed", "finish_fold"]


@dataclass(frozen=True, slots=True)
class ErrorTarget:
    probe_offset: int
    expected: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Test:
    """The DAG owns the ordered predicates. Both successors use placement IDs."""

    node_id: int
    next: tuple[int, ...]
    otherwise: int


TerminalTarget: TypeAlias = BranchTarget | ExitTarget | ErrorTarget
Placement: TypeAlias = Test | TerminalTarget
ConsumeRequirements: TypeAlias = tuple[tuple[int, frozenset[str]], ...]


@dataclass(frozen=True, slots=True)
class DecisionExecutionPlan:
    site: DecisionSite
    form: Literal["structured", "shared_dispatch", "flat_dispatch"]
    root_placement: int
    placements: tuple[Placement, ...]
    dispatch_entries: tuple[int, ...]
    merge_result: bool


@dataclass(frozen=True, slots=True)
class Arm:
    outcome: AlternativeOutcome
    facts: tuple[DecisionPathFact, ...] | None
    target: BranchTarget
    cost: int
    consumes: ConsumeRequirements = ()


@dataclass(frozen=True, slots=True)
class DecisionContext:
    """Temporary view of the final IR, discarded after planning or validation."""

    site: DecisionSite
    decision: CanonicalDecision
    arms: tuple[Arm, ...]
    exit: ExitTarget | None = None
    exit_cost: int = 1
    merge_result: bool = False
    exit_consumes: ConsumeRequirements = ()
    flatten: bool = False

    def weight(self, placement: Placement) -> int:
        if isinstance(placement, BranchTarget):
            return self.arms[placement.index].cost
        if isinstance(placement, ExitTarget):
            return self.exit_cost
        if isinstance(placement, Test):
            return 1 + len(placement.next)
        return 1


def _bind(context: DecisionContext) -> tuple[Placement, ...]:
    """Only prefixes of explicit specializations distinguish paths to a node."""
    dag = context.decision.dag
    ordinary: dict[AlternativeOutcome, BranchTarget] = {}
    specialized: dict[tuple[DecisionPathFact, ...], Arm] = {}
    prefixes: set[tuple[DecisionPathFact, ...]] = set()
    for arm in context.arms:
        if arm.facts is None:
            if arm.outcome in ordinary:
                raise ValueError("ambiguous ordinary decision branch")
            ordinary[arm.outcome] = arm.target
        else:
            if arm.facts in specialized:
                raise ValueError("ambiguous specialized decision branch")
            specialized[arm.facts] = arm
            prefixes.update(arm.facts[:n] for n in range(len(arm.facts) + 1))

    # IDs are postorder. Equal continuations, including those reached after
    # different prefixes, have one logical address before placement.
    ids: dict[Placement, int] = {}
    visited: dict[tuple[int, tuple[DecisionPathFact, ...] | None, int], int] = {}

    def intern(item: Placement) -> int:
        return ids.setdefault(item, len(ids))

    def visit(index: int, path: tuple[DecisionPathFact, ...] | None, offset: int) -> int:
        if not 0 <= index < len(dag.nodes):
            raise ValueError("decision DAG target out of range")
        node = dag.nodes[index]
        if isinstance(node, LookaheadDecision) and (
            node.offset != offset + 1 or node.offset >= dag.lookahead
        ):
            raise ValueError("decision DAG probe out of order or out of range")
        key = (index, path, offset if isinstance(node, ImmediateError) else 0)
        if key in visited:
            return visited[key]
        target: Placement
        if isinstance(node, LookaheadDecision):
            children = []
            for edge in node.edges:
                prefix = None
                if path is not None:
                    candidate = (*path, DecisionPathFact(node.offset, edge.predicate))
                    if candidate in prefixes:
                        prefix = candidate
                children.append(visit(edge.target, prefix, node.offset))
            otherwise = intern(ErrorTarget(node.offset, node.expected))
            target = Test(index, tuple(children), otherwise)
        elif isinstance(node, CommitAlternative):
            arm = specialized.get(path) if path is not None else None
            if arm is not None:
                if arm.outcome != node.outcome or node.outcome in ordinary:
                    raise ValueError("contradictory specialized decision branch")
                target = arm.target
            elif node.outcome in ordinary:
                target = ordinary[node.outcome]
            else:
                raise ValueError("no branch for reachable decision path")
        elif isinstance(node, ExitDecision):
            if context.exit is None:
                raise ValueError("unexpected exit in decision")
            target = context.exit
        else:
            target = ErrorTarget(max(offset, 0), node.expected)
        visited[key] = intern(target)
        return visited[key]

    visit(dag.root, () if specialized else None, -1)
    return tuple(ids)


def _successors(item: Placement) -> tuple[int, ...]:
    return (*item.next, item.otherwise) if isinstance(item, Test) else ()


def _entries(items: Sequence[Placement], flatten: bool) -> tuple[int, ...]:
    """Postorder guarantees that every jump moves forward in the emitted code."""
    incoming = [0] * len(items)
    for index, item in enumerate(items):
        for child in _successors(item):
            if not 0 <= child < index:
                raise ValueError("decision placement must point to an earlier ID")
            incoming[child] += 1
    if not items or 0 in incoming[:-1]:
        raise ValueError("empty or unreachable decision placement")
    return tuple(
        i for i in reversed(range(len(items) - 1))
        if incoming[i] > 1 or (flatten and not isinstance(items[i], ErrorTarget))
    )


def _fits_budget(
    context: DecisionContext,
    items: Sequence[Placement],
    budget: int,
) -> bool:
    # One copy of each distinct placement is free. Bound multiplicity even
    # for an exponentially branching DAG before allocating any extra copies.
    copies = [0] * len(items)
    copies[-1] = 1
    for index in reversed(range(len(items))):
        item = items[index]
        budget -= (copies[index] - 1) * context.weight(item)
        if budget < 0:
            return False
        for child in _successors(item):
            copies[child] = min(budget + 2, copies[child] + copies[index])
    return True


def plan_decision(
    context: DecisionContext, profile: ExecutionProfile
) -> DecisionExecutionPlan:
    logical = _bind(context)
    shared = _entries(logical, context.flatten)
    if context.flatten and shared:
        return DecisionExecutionPlan(
            context.site, "flat_dispatch", len(logical) - 1, logical, shared,
            context.merge_result,
        )
    if shared and not _fits_budget(context, logical, profile.duplication_budget):
        return DecisionExecutionPlan(
            context.site, "shared_dispatch", len(logical) - 1, logical, shared,
            context.merge_result,
        )
    if shared:
        tree: list[Placement] = []

        def copy(index: int) -> int:
            item = logical[index]
            if isinstance(item, Test):
                item = replace(
                    item,
                    next=tuple(copy(child) for child in item.next),
                    otherwise=copy(item.otherwise),
                )
            tree.append(item)
            return len(tree) - 1

        copy(len(logical) - 1)
        logical = tuple(tree)
    return DecisionExecutionPlan(
        context.site, "structured", len(logical) - 1, logical, (), context.merge_result
    )


def _verify_consumes(context: DecisionContext, plan: DecisionExecutionPlan) -> None:
    """Prove every omitted validation from actual probes on every incoming path."""
    if not context.exit_consumes and not any(arm.consumes for arm in context.arms):
        return
    # The placement IDs are postorder, so all predecessors have contributed
    # before a node is visited. Keep only offsets known on *every* path.
    incoming: dict[int, tuple[frozenset[str], ...]] = {plan.root_placement: ()}
    for address in reversed(range(len(plan.placements))):
        item = plan.placements[address]
        if isinstance(item, ErrorTarget):
            continue
        facts = incoming.pop(address)
        if isinstance(item, Test):
            node = context.decision.dag.nodes[item.node_id]
            assert isinstance(node, LookaheadDecision)
            for edge, child in zip(node.edges, item.next, strict=True):
                observed = (*facts, frozenset(edge.predicate.token_types))
                if child in incoming:
                    observed = tuple(a | b for a, b in zip(incoming[child], observed))
                incoming[child] = observed
            continue
        required = (
            context.arms[item.index].consumes
            if isinstance(item, BranchTarget)
            else context.exit_consumes
        )
        for offset, proven in required:
            if offset >= len(facts) or not facts[offset] <= proven:
                raise ValueError(
                    f"unproven ConsumeKnownSymbol at {context.site}, offset {offset}"
                )


def verify_decision(
    context: DecisionContext, plan: DecisionExecutionPlan, profile: ExecutionProfile
) -> int:
    """Check reachable DAG/placement pairs, independently of prefix binding."""
    items = plan.placements
    if plan.merge_result != context.merge_result:
        raise ValueError("wrong result receiver for decision")
    if plan.site != context.site or plan.root_placement != len(items) - 1:
        raise ValueError("wrong decision site or root placement")
    entries = _entries(items, context.flatten)
    if entries != plan.dispatch_entries:
        raise ValueError("missing, extra or out-of-order dispatch entries")

    dag = context.decision.dag
    candidates = tuple(i for i, arm in enumerate(context.arms) if arm.facts is not None)
    ordinary: dict[AlternativeOutcome, list[int]] = {}
    for i, arm in enumerate(context.arms):
        if arm.facts is None:
            ordinary.setdefault(arm.outcome, []).append(i)
    reached: set[int] = set()
    seen: set[tuple[int, int, tuple[int, ...], int]] = set()

    def check(index: int, address: int, active: tuple[int, ...], offset: int) -> None:
        key = (index, address, active, offset)
        if key in seen:
            return
        seen.add(key)
        if not 0 <= index < len(dag.nodes):
            raise ValueError("decision DAG target out of range")
        node = dag.nodes[index]
        item = items[address]
        if isinstance(node, LookaheadDecision):
            if (
                not isinstance(item, Test)
                or item.node_id != index
                or node.offset != offset + 1
                or node.offset >= dag.lookahead
                or len(item.next) != len(node.edges)
                or items[item.otherwise] != ErrorTarget(node.offset, node.expected)
            ):
                raise ValueError("test or missing-edge error differs from DAG")
            for edge, child in zip(node.edges, item.next, strict=True):
                residual = tuple(
                    i for i in active
                    if (facts := context.arms[i].facts)
                    and node.offset < len(facts)
                    and facts[node.offset] == DecisionPathFact(node.offset, edge.predicate)
                )
                check(edge.target, child, residual, node.offset)
        elif isinstance(node, CommitAlternative):
            matches = [
                i for i in active
                if context.arms[i].outcome == node.outcome
                and len(context.arms[i].facts or ()) == offset + 1
            ]
            matches.extend(ordinary.get(node.outcome, ()))
            if len(matches) != 1 or item != context.arms[matches[0]].target:
                raise ValueError("wrong or ambiguous branch body or result")
            reached.add(matches[0])
        elif isinstance(node, ExitDecision):
            if item != context.exit:
                raise ValueError("wrong decision exit")
        elif item != ErrorTarget(max(offset, 0), node.expected):
            raise ValueError("wrong immediate error")

    check(dag.root, plan.root_placement, candidates, -1)
    if not reached.issuperset(candidates):
        raise ValueError("unreachable specialized decision branch")
    _verify_consumes(context, plan)

    # Reconstruct unique continuations from the *supplied* placements. This
    # also detects plans that quietly mix sharing and uncontrolled copying.
    distinct: dict[Placement, int] = {}
    canonical: list[int] = []
    cost = 0
    for item in items:
        cost += context.weight(item)
        if isinstance(item, Test):
            item = replace(
                item,
                next=tuple(canonical[i] for i in item.next),
                otherwise=canonical[item.otherwise],
            )
        canonical.append(distinct.setdefault(item, len(distinct)))
    # Verify the planner's top-down multiplicity calculation independently.
    # Postorder lets us bound the expanded cost of each subtree, even for
    # a supplied DAG with exponentially many paths.
    limit = sum(context.weight(item) for item in distinct) + profile.duplication_budget
    expanded: list[int] = []
    for item in distinct:
        weight = context.weight(item) + sum(expanded[i] for i in _successors(item))
        expanded.append(min(weight, limit + 1))
    fits = expanded[-1] <= limit
    if context.flatten and entries:
        if plan.form != "flat_dispatch" or len(distinct) != len(items):
            raise ValueError("expected flat decision without duplication")
    elif fits:
        if entries or plan.form != "structured":
            raise ValueError("expected structured decision")
    elif not entries or plan.form != "shared_dispatch" or len(distinct) != len(items):
        raise ValueError("expected shared decision within duplication budget")
    return cost + (len(entries) + 1 if entries else 0)


class DecisionEmitter(Protocol):
    """A target supplies syntax. The traversal owns every probe and jump."""

    indent_step: str

    def probe(self, indent: str, offset: int) -> list[str]: ...
    def condition(
        self, indent: str, offset: int, token_types: tuple[str, ...], first: bool
    ) -> list[str]: ...
    def otherwise(self, indent: str) -> list[str]: ...
    def end_if(self, indent: str) -> list[str]: ...
    def terminal(self, indent: str, target: TerminalTarget) -> list[str]: ...
    def set_state(self, indent: str, entry: int) -> list[str]: ...
    def begin_entry(self, indent: str, entry: int) -> list[str]: ...


def emit_decision(
    plan: DecisionExecutionPlan,
    decision: CanonicalDecision,
    indent: str,
    emitter: DecisionEmitter,
) -> list[str]:
    lines: list[str] = []
    entries = frozenset(plan.dispatch_entries)

    def edge(child: int, level: str) -> None:
        if child in entries:
            lines.extend(emitter.set_state(level, child))
        else:
            emit(child, level)

    def emit(index: int, level: str) -> None:
        item = plan.placements[index]
        if not isinstance(item, Test):
            lines.extend(emitter.terminal(level, item))
            return
        node = decision.dag.nodes[item.node_id]
        assert isinstance(node, LookaheadDecision)
        lines.extend(emitter.probe(level, node.offset))
        nested = level + emitter.indent_step
        for position, (test, child) in enumerate(zip(node.edges, item.next, strict=True)):
            lines.extend(
                emitter.condition(level, node.offset, test.predicate.token_types, position == 0)
            )
            edge(child, nested)
        lines.extend(emitter.otherwise(level))
        edge(item.otherwise, nested)
        lines.extend(emitter.end_if(level))

    # The graph is acyclic. An entry can only select an entry later in this
    # sequence. No dispatcher loop can intercept an enclosing break/continue.
    if entries:
        lines.extend(emitter.set_state(indent, -1))
    emit(plan.root_placement, indent)
    for entry in plan.dispatch_entries:
        lines.extend(emitter.begin_entry(indent, entry))
        emit(entry, indent + emitter.indent_step)
        lines.extend(emitter.end_if(indent))
    return lines
