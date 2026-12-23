"""Hypothetical simulator contracts; no manager ownership or transfer state."""
from dataclasses import dataclass
from decimal import Decimal

from fpl_optimizer.schemas.optimization import LineupSolution, SolveStatus
from fpl_optimizer.schemas.transfers import CandidateExclusion, TransferPlayer

# The existing candidate record contains identity, price, prediction and eligibility;
# it carries no owned/selling-price/F/T state. Share it without a second schema.
SimulatorPlayer = TransferPlayer


@dataclass(frozen=True)
class SimulatorInputs:
    players: tuple[SimulatorPlayer, ...]
    season_id: str
    budget_tenths: int = 1000
    locked_ids: tuple[int, ...] = ()
    excluded_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class SimulatorSolution:
    squad: tuple[int, ...]
    lineup: LineupSolution
    total_cost_tenths: int
    remaining_budget_tenths: int

    @property
    def score_units(self) -> int:
        return self.lineup.score_units

    @property
    def score_points(self) -> Decimal:
        return self.lineup.score_points


@dataclass(frozen=True)
class SimulatorResult:
    status: SolveStatus
    solution: SimulatorSolution | None
    problem_status: int | None
    solution_status: int | None
    reason: str | None
    budget_tenths: int
    budget_is_default: bool
    eligible_candidate_count: int
    excluded_candidates: tuple[CandidateExclusion, ...]
    time_budget_seconds: float
    elapsed_seconds: float
    hypothetical: bool = True
    model_version: str = "hypothetical-simulator-v1"
    fewer_transfers_stage: str = "not_applicable"
    bench_bank_stages: str = "not_enabled"

    def __post_init__(self) -> None:
        if self.hypothetical is not True:
            raise ValueError("simulator results must be hypothetical")
