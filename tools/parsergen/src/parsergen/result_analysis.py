"""Possible constructors of results and decorator receivers in the final Parser IR."""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .direct_render_analysis import BranchTarget, DecisionSite, ExitTarget, ParserExecutionPlan
from .model import NonterminalCall
from .parser_ir import (
    AppendCollection, BindScalar, BoundValue, ConcatScalar, ConstructNode, DiscardSymbol,
    Dispatch, DispatchValue, ExtendCollection, FoldLeftValue, IncrementScalar,
    LeftFold, Operation, OptionalBranch, ParseBranchValue, ParseSymbol, ParserIr, RepeatLoop,
    ResolvedRegion, WrapOptional, WrapValue, sequence_result,
)
from .recursion_plan import IrSite, child_site


@dataclass(frozen=True, slots=True)
class ResultAnalysis:
    production_constructors: Mapping[str, frozenset[str]]
    wrap_targets: Mapping[IrSite, frozenset[str]]


def analyze_results(parser_ir: ParserIr, plan: ParserExecutionPlan) -> ResultAnalysis:
    """Use the verified execution plan for this exact IR."""
    graph = _ResultGraph(parser_ir, plan)
    for production in parser_ir.productions:
        for alt in production.alternatives:
            site = IrSite(production.name, alt.index, ())
            active = production.decision is None or site in graph.branches
            selected = sequence_result(alt.operations, alt.result_index)
            graph.sequence(site, alt.operations, selected, active)
            graph.users[site].add(production.name)
    return graph.solve()


# DecisionSite separates the accepted arms of a decorator or the running fold
# accumulator from the operation's result after the decision exits.
_Vertex = str | IrSite | DecisionSite


class _ResultGraph:
    def __init__(self, parser_ir: ParserIr, plan: ParserExecutionPlan) -> None:
        self.productions = dict.fromkeys(p.name for p in parser_ir.productions)
        self.wraps: dict[IrSite, _Vertex] = {}
        self.names: dict[_Vertex, set[str]] = defaultdict(set)
        self.users: dict[_Vertex, set[_Vertex]] = defaultdict(set)
        self.branches: dict[IrSite, BranchTarget] = {}
        self.exits: dict[DecisionSite, ExitTarget] = {}
        self.decisions = plan.decisions
        for decision in plan.decisions.values():
            for target in decision.placements:
                if isinstance(target, BranchTarget):
                    self.branches[target.body] = target
                elif isinstance(target, ExitTarget):
                    self.exits[decision.site] = target

    def solve(self) -> ResultAnalysis:
        pending = deque((v, name) for v, names in self.names.items() for name in names)
        while pending:
            source, name = pending.popleft()
            for dest in self.users.get(source, ()):
                if name not in self.names[dest]:
                    self.names[dest].add(name)
                    pending.append((dest, name))
        return ResultAnalysis(
            MappingProxyType({p: frozenset(self.names[p]) for p in self.productions}),
            MappingProxyType({s: frozenset(self.names[v]) for s, v in self.wraps.items()}),
        )

    def sequence(
        self, site: IrSite, operations: tuple[Operation, ...],
        selected: ConstructNode | int | None, active: bool,
        fold: DecisionSite | None = None,
    ) -> bool:
        """Visit even dead suffixes for empty wrap facts. Only a completed body returns."""
        for index, op in enumerate(operations):
            child = child_site(site, "operation", index)
            active = self.operation(child, op, active, fold)
        if active:
            if isinstance(selected, ConstructNode):
                self.names[site].add(selected.constructor)
            elif selected is not None:
                self.users[child_site(site, "operation", selected)].add(site)
        return active

    def operation(
        self, site: IrSite, op: Operation | BoundValue, active: bool, fold: DecisionSite | None,
    ) -> bool:
        """Can control pass this local operation? Calls are opaque, even for scalar results."""
        if isinstance(op, (ParseSymbol, DiscardSymbol)) and isinstance(op.symbol, NonterminalCall):
            if op.symbol.name not in self.productions:
                raise ValueError(f"unknown production {op.symbol.name!r}")
            if active and isinstance(op, ParseSymbol):
                self.users[op.symbol.name].add(site)
        elif isinstance(op, FoldLeftValue):
            assert fold is not None
            if active:
                self.users[fold].add(site)
        elif isinstance(op, ResolvedRegion):
            body = child_site(site, "region", 0)
            self.users[body].add(site)
            return self.sequence(body, op.operations, op.result_index, active, fold)
        elif isinstance(op, ParseBranchValue):
            return self.sequence(site, op.operations, op.result_index, active, fold)
        elif isinstance(op, DispatchValue):
            completed = False
            for index, branch in enumerate(op.branches):
                body = child_site(site, "value_branch", index)
                completed |= self.operation(body, branch.value, active and body in self.branches, fold)
                self.users[body].add(site)
            return completed
        elif isinstance(op, WrapValue):
            active = self.operation(child_site(site, "seed", 0), op.seed, active, fold)
            value = child_site(site, "value", 0)
            self.users[value].add(site)
            self.wraps[site] = site
            return self.operation(value, op.value, active, fold)
        elif isinstance(op, (
            BindScalar, AppendCollection, ExtendCollection, ConcatScalar, IncrementScalar,
        )):
            return self.operation(child_site(site, "value", 0), op.value, active, fold)
        elif isinstance(op, (Dispatch, RepeatLoop, OptionalBranch, WrapOptional)):
            return self.group(site, op, active, fold)
        elif isinstance(op, LeftFold):
            return self.fold(site, op, active)
        return active

    def group(
        self, site: IrSite, op: Dispatch | RepeatLoop | OptionalBranch | WrapOptional,
        active: bool, fold: DecisionSite | None,
    ) -> bool:
        decision = DecisionSite(site)
        exit_target = self.exits.get(decision)
        completed = False
        if isinstance(op, WrapOptional):
            seed = child_site(site, "seed", 0)
            active = self.operation(seed, op.seed, active, fold)
            self.wraps[site] = decision
            self.users[decision].add(site)
            if active and exit_target == ExitTarget("keep_seed"):
                self.users[seed].add(site)
                completed = True
        for index, branch in enumerate(op.branches):
            body = child_site(site, "branch", index)
            target = self.branches.get(body)
            selected = target.result_index if target else None
            if isinstance(op, WrapOptional):
                selected = sequence_result(branch.operations, selected)
                self.users[body].add(decision)
            elif self.decisions[decision].merge_result:
                self.users[body].add(site)
            reachable = active and target is not None
            completed |= self.sequence(body, branch.operations, selected, reachable, fold)
        if isinstance(op, RepeatLoop):
            return active and exit_target == ExitTarget("break")
        if isinstance(op, OptionalBranch):
            completed |= self.sequence(
                child_site(site, "exit", 0), op.exit_operations, None,
                active and exit_target == ExitTarget("optional_exit"), fold,
            )
        return completed

    def fold(self, site: IrSite, op: LeftFold, active: bool) -> bool:
        accumulator = DecisionSite(site, "fold_step")
        has_base = False
        for index, branch in enumerate(op.base_branches):
            body = child_site(site, "base_branch", index)
            reachable = active and (op.base_decision is None or body in self.branches)
            selected = sequence_result(branch.operations, branch.result_index)
            has_base |= self.sequence(body, branch.operations, selected, reachable)
            self.users[body].add(accumulator)
        for index, branch in enumerate(op.recursive_branches):
            body = child_site(site, "recursive_branch", index)
            target = self.branches.get(body)
            selected = sequence_result(branch.operations, branch.result_index)
            reachable = has_base and target is not None
            self.sequence(body, branch.operations, selected, reachable, accumulator)
            if target and target.update_accumulator:
                self.users[body].add(accumulator)
        if has_base and self.exits.get(accumulator) == ExitTarget("finish_fold"):
            self.users[accumulator].add(site)
            return True
        return False
