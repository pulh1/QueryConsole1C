"""Plan control flow over the final ParserIr for all direct backends."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal

from .canonical_select import AlternativeOutcome
from .decision_dag import validate_decision_structure
from .decision_execution import (
    Arm,
    BranchTarget,
    DecisionContext,
    DecisionEmitter,
    DecisionExecutionPlan,
    DecisionSite,
    ErrorTarget,
    ExecutionProfile,
    ExitTarget,
    Placement,
    TerminalTarget,
    Test,
    emit_decision,
    plan_decision,
    verify_decision,
)
from .model import Constant, IdentifierRef, Lexeme, NonterminalCall, Terminal
from .parser_ir import (
    AlternativeIr,
    AppendCollection,
    BindScalar,
    BranchIr,
    ConcatScalar,
    ConsumeKnownSymbol,
    ConstructNode,
    DiscardSymbol,
    Dispatch,
    DispatchValue,
    ExtendCollection,
    FoldLeftValue,
    IncrementScalar,
    LeftFold,
    Operation,
    OptionalBranch,
    ParseBranchValue,
    ParseSymbol,
    ParserIr,
    RepeatLoop,
    ResolvedRegion,
    UndefinedValue,
    WrapOptional,
    WrapValue,
    produces_transparent_value,
    sequence_result,
)
from .recursion_plan import (
    IrSite,
    RecursionPlan,
    analyze_recursion_plan,
    child_site,
)


__all__ = (
    "BranchTarget", "DecisionEmitter", "DecisionExecutionPlan", "DecisionSite",
    "ErrorTarget", "ExecutionProfile", "ExitTarget", "ParserExecutionPlan",
    "Placement", "TerminalTarget", "Test", "emit_decision", "plan_execution",
    "verify_execution_plan",
)


@dataclass(frozen=True, slots=True)
class ParserExecutionPlan:
    recursion_plan: RecursionPlan
    decisions: Mapping[DecisionSite, DecisionExecutionPlan]
    profile: ExecutionProfile


@dataclass(slots=True)
class _Cursor:
    """Relative to the decision that selected the current body."""

    offset: int | None = 0
    consumes: list[tuple[int, frozenset[str]]] = field(default_factory=list)

    def advance(self) -> None:
        if self.offset is not None:
            self.offset += 1


def _provides_value(operation: Operation) -> bool:
    # A terminal may be explicitly captured even if it does not become the
    # default transparent result inferred by the IR builder.
    return (
        isinstance(operation, (ParseSymbol, UndefinedValue))
        or produces_transparent_value(operation)
    )


class _DecisionTraversal:
    """Visit each IR site bottom-up so a copy includes all nested decisions."""

    def __init__(
        self,
        profile: ExecutionProfile,
        supplied: Mapping[DecisionSite, DecisionExecutionPlan] | None = None,
    ) -> None:
        self.profile = profile
        self.supplied = supplied
        self.decisions: dict[DecisionSite, DecisionExecutionPlan] = {}

    def _decision(self, context: DecisionContext) -> int:
        decision = context.decision
        if context.site.owner.production in self.flat_productions:
            context = replace(context, flatten=True)
        validate_decision_structure(decision.dag)
        if decision.source.production != decision.dag.production:
            raise ValueError("decision source and DAG productions differ")
        if decision.source.lookahead != decision.dag.lookahead:
            raise ValueError("canonical decision DAG lookahead differs")
        if decision.source.lookahead > self.lookahead:
            raise ValueError("canonical decision exceeds Parser IR lookahead")
        if context.site in self.decisions:
            raise ValueError(f"duplicate IR site {context.site}")
        if self.supplied is None:
            plan = plan_decision(context, self.profile)
        else:
            if context.site not in self.supplied:
                raise ValueError(f"missing decision at {context.site}")
            plan = self.supplied[context.site]
        cost = verify_decision(context, plan, self.profile)
        self.decisions[context.site] = plan
        return cost

    def analyze(self, parser_ir: ParserIr, recursion: RecursionPlan) -> None:
        self.lookahead = parser_ir.lookahead
        # Each nested sequence can introduce another k probes around its
        # body. Use the full production's sites before placing any branch.
        self.flat_productions = {
            sequence.site.production
            for sequence in recursion.sequence_liveness
            if (1 + len(sequence.site.trail) // 2) * self.lookahead
            > self.profile.max_inline_probe_depth
        }
        self.identifiers = {
            definition.label: frozenset(definition.token_types)
            for definition in parser_ir.matcher_definitions
        }
        for production in parser_ir.productions:
            arms = tuple(
                self._arm(IrSite(production.name, alt.index, ()), index, alt)
                for index, alt in enumerate(production.alternatives)
            )
            if production.decision is not None:
                self._decision(DecisionContext(
                    DecisionSite(IrSite(production.name, None, ())),
                    production.decision,
                    arms,
                ))
            elif len(arms) != 1:
                raise ValueError("an unconditional production needs exactly one alternative")
            elif any(arm.consumes for arm in arms):
                raise ValueError("unconditional ConsumeKnownSymbol without a decision")
        if self.supplied is not None and self.supplied.keys() != self.decisions.keys():
            raise ValueError("execution plan contains unknown decision sites")

    def _arm(
        self,
        site: IrSite,
        index: int,
        body: AlternativeIr | BranchIr | ParseBranchValue,
        outcome: AlternativeOutcome | None = None,
        *,
        fold_step: bool = False,
    ) -> Arm:
        if isinstance(body, AlternativeIr):
            outcome = AlternativeOutcome(site.production, body.index + 1)
        elif isinstance(body, BranchIr):
            outcome = body.outcome
        assert outcome is not None
        if isinstance(body, ParseBranchValue) and body.result_index is None:
            raise ValueError(f"result unavailable at {site}")
        cursor = _Cursor()
        cost = 1 + self._sequence(site, body.operations, cursor, body.result_index)
        return Arm(
            outcome,
            body.path_facts if isinstance(body, BranchIr) else None,
            BranchTarget(
                site, index, body.result_index,
                update_accumulator=(
                    fold_step and isinstance(
                        sequence_result(body.operations, body.result_index), ConstructNode
                    )
                ),
            ),
            cost,
            tuple(cursor.consumes),
        )

    def _branches(
        self,
        site: IrSite,
        branches: tuple[BranchIr, ...],
        kind: Literal["branch", "base_branch", "recursive_branch"] = "branch",
    ) -> tuple[Arm, ...]:
        return tuple(
            self._arm(
                child_site(site, kind, index), index, branch,
                fold_step=kind == "recursive_branch",
            )
            for index, branch in enumerate(branches)
        )

    def _sequence(
        self,
        site: IrSite,
        operations: tuple[Operation, ...],
        cursor: _Cursor,
        result_index: int | None = None,
    ) -> int:
        if result_index is not None and (
            not 0 <= result_index < len(operations)
            or not _provides_value(operations[result_index])
        ):
            raise ValueError(f"result unavailable at {site}, slot {result_index}")
        return sum(
            self._operation(child_site(site, "operation", index), operation, cursor)
            for index, operation in enumerate(operations)
        )

    def _consume(self, site: IrSite, op: ConsumeKnownSymbol, cursor: _Cursor) -> None:
        symbol = op.symbol
        if isinstance(symbol, (Terminal, Constant)):
            accepted = frozenset((symbol.token_type,))
        elif isinstance(symbol, Lexeme):
            accepted = frozenset((symbol.text,))
        elif isinstance(symbol, IdentifierRef):
            accepted = self.identifiers.get(symbol.name, frozenset())
        else:
            raise ValueError(f"invalid ConsumeKnownSymbol at {site}")
        proven = frozenset(op.proven_token_types)
        if cursor.offset is None or "$" in proven or not proven <= accepted:
            raise ValueError(f"invalid ConsumeKnownSymbol proof at {site}")
        cursor.consumes.append((cursor.offset, proven))
        cursor.advance()

    def _operation(self, site: IrSite, operation: Operation, cursor: _Cursor) -> int:
        if isinstance(operation, ConsumeKnownSymbol):
            self._consume(site, operation, cursor)
            return 1
        if isinstance(operation, (ParseSymbol, DiscardSymbol)):
            if isinstance(operation.symbol, NonterminalCall):
                cursor.offset = None
            else:
                cursor.advance()
            return 1
        if isinstance(operation, ResolvedRegion):
            return 1 + self._sequence(
                child_site(site, "region", 0), operation.operations, cursor, operation.result_index
            )
        if isinstance(operation, (Dispatch, RepeatLoop, OptionalBranch, WrapOptional)):
            cost = 1
            merge_result = False
            if isinstance(operation, (Dispatch, OptionalBranch)):
                # The optional exit supplies an absent value separately.
                # Only committing arms must agree on the result slot.
                merge_result = produces_transparent_value(operation)
                if not merge_result and any(
                    branch.result_index is not None for branch in operation.branches
                ):
                    raise ValueError("control-flow branches have inconsistent semantic results")
            exit_target = None
            exit_cost = 1
            exit_cursor = _Cursor()
            if isinstance(operation, RepeatLoop):
                exit_target = ExitTarget("break")
            elif isinstance(operation, OptionalBranch):
                exit_target = ExitTarget("optional_exit")
                exit_cost += self._sequence(
                    child_site(site, "exit", 0), operation.exit_operations, exit_cursor
                )
            elif isinstance(operation, WrapOptional):
                if not _provides_value(operation.seed):
                    raise ValueError(f"seed result unavailable at {site}")
                for branch in operation.branches:
                    if sequence_result(branch.operations, branch.result_index) is None:
                        raise ValueError("returned-child decorator branch has no value")
                cost += self._operation(child_site(site, "seed", 0), operation.seed, cursor)
                exit_target = ExitTarget("keep_seed")
            # Unresolved control flow can advance by different amounts.
            # Each nested decision proves its own operations from fresh probes.
            cursor.offset = None
            return cost + self._decision(DecisionContext(
                DecisionSite(site),
                operation.decision,
                self._branches(site, operation.branches),
                exit_target,
                exit_cost,
                merge_result=merge_result,
                exit_consumes=tuple(exit_cursor.consumes),
            ))
        if isinstance(operation, WrapValue):
            if not _provides_value(operation.seed):
                raise ValueError(f"seed result unavailable at {site}")
            return (
                1 + self._operation(child_site(site, "seed", 0), operation.seed, cursor)
                + self._bound_value(child_site(site, "value", 0), operation.value, cursor)
            )
        if isinstance(operation, LeftFold):
            cursor.offset = None
            base = self._branches(site, operation.base_branches, "base_branch")
            if operation.base_decision is None:
                if len(base) != 1:
                    raise ValueError("an unconditional fold needs exactly one base")
                if base[0].consumes:
                    raise ValueError("unconditional ConsumeKnownSymbol in fold base")
                cost = base[0].cost
            else:
                cost = self._decision(DecisionContext(
                    DecisionSite(site, "fold_base"), operation.base_decision, base
                ))
            return 1 + cost + self._decision(DecisionContext(
                DecisionSite(site, "fold_step"),
                operation.recursive_decision,
                self._branches(site, operation.recursive_branches, "recursive_branch"),
                ExitTarget("finish_fold"),
            ))
        if isinstance(
            operation, (BindScalar, AppendCollection, ExtendCollection, ConcatScalar, IncrementScalar)
        ):
            return 1 + self._bound_value(child_site(site, "value", 0), operation.value, cursor)
        return 1

    def _bound_value(self, site: IrSite, value: object, cursor: _Cursor) -> int:
        if isinstance(value, FoldLeftValue):
            # The innermost fold owns the accumulator, including when a new
            # fold's base occurs inside another fold's recursive step.
            for kind, _ in reversed(site.trail):
                if kind == "recursive_branch":
                    return 1
                if kind == "base_branch":
                    break
            raise ValueError("fold-left value used outside LeftFold recursive step")
        if isinstance(value, DispatchValue):
            cursor.offset = None
            arms = tuple(
                self._arm(child_site(site, "value_branch", index), index, branch.value, branch.outcome)
                for index, branch in enumerate(value.branches)
            )
            return 1 + self._decision(DecisionContext(DecisionSite(site), value.decision, arms))
        if isinstance(value, ParseBranchValue):
            if value.result_index is None:
                raise ValueError(f"result unavailable at {site}")
            return 1 + self._sequence(site, value.operations, cursor, value.result_index)
        if isinstance(value, Operation):
            if not _provides_value(value):
                raise ValueError(f"bound result unavailable at {site}")
            return self._operation(site, value, cursor)
        return 1


def plan_execution(
    parser_ir: ParserIr, profile: ExecutionProfile = ExecutionProfile()
) -> ParserExecutionPlan:
    recursion = analyze_recursion_plan(parser_ir.source_grammar, parser_ir)
    traversal = _DecisionTraversal(profile)
    traversal.analyze(parser_ir, recursion)
    return ParserExecutionPlan(recursion, MappingProxyType(traversal.decisions), profile)


def verify_execution_plan(parser_ir: ParserIr, plan: ParserExecutionPlan) -> None:
    """Validate an externally supplied plan against this exact set of IR sites."""
    if plan.recursion_plan != analyze_recursion_plan(parser_ir.source_grammar, parser_ir):
        raise ValueError("recursion plan differs from final IR")
    _DecisionTraversal(plan.profile, plan.decisions).analyze(parser_ir, plan.recursion_plan)
