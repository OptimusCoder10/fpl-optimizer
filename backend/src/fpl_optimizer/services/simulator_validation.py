"""Independent simulator checks; no solver, builder or preparation imports."""
from collections import Counter

from fpl_optimizer.schemas.simulator import SimulatorInputs, SimulatorSolution
from fpl_optimizer.services.optimization_validation import validate_lineup_solution


def validate_simulator_solution(inputs: SimulatorInputs, solution: SimulatorSolution) -> None:
    players = {p.player_id: p for p in inputs.players}
    selected = set(solution.squad)
    if (len(solution.squad) != 15 or len(selected) != 15
            or any(type(i) is not int or i not in players for i in selected)):
        raise ValueError("invalid simulator squad membership")
    squad = tuple(players[i] for i in solution.squad)
    if Counter(p.position for p in squad) != {"GK": 2, "DEF": 5, "MID": 5, "FWD": 3}:
        raise ValueError("invalid simulator squad positions")
    if any(count > 3 for count in Counter(p.club_id for p in squad).values()):
        raise ValueError("simulator squad exceeds club limit")
    if not set(inputs.locked_ids) <= selected or set(inputs.excluded_ids) & selected:
        raise ValueError("violated simulator lock or exclusion")
    for p in squad:
        if (p.season_id != inputs.season_id or not p.can_select or not p.can_transact
                or p.removed or p.score_m is None or not p.availability_resolved):
            raise ValueError("ineligible simulator selection")
    cost = sum(p.current_price_tenths for p in squad)
    if (type(solution.total_cost_tenths) is not int or solution.total_cost_tenths != cost
            or type(solution.remaining_budget_tenths) is not int
            or solution.remaining_budget_tenths != inputs.budget_tenths - cost
            or cost > inputs.budget_tenths):
        raise ValueError("invalid simulator cost or remaining budget")
    validate_lineup_solution(tuple(p.lineup_player() for p in squad), solution.lineup)
