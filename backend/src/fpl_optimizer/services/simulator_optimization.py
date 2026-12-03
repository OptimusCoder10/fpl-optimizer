"""Pure hypothetical squad simulator: a single primary solve under one deadline."""
from dataclasses import asdict, replace
import math
import time

import pulp

from fpl_optimizer.schemas.simulator import (
    SimulatorInputs, SimulatorPlayer, SimulatorResult, SimulatorSolution,
)
from fpl_optimizer.schemas.transfers import CandidateExclusion
from fpl_optimizer.services import optimization_engine as runtime
from fpl_optimizer.services.optimization_common import (
    validate_candidate, purchase_exclusion_reasons, build_squad_model,
    add_selection_constraints, integer_value,
)
from fpl_optimizer.services.simulator_validation import validate_simulator_solution


def _prepare(inputs, time_budget):
    if not isinstance(inputs, SimulatorInputs):
        raise ValueError("expected SimulatorInputs")
    if (type(time_budget) not in (int, float) or not 0 < time_budget <= 1e308
            or not math.isfinite(time_budget)):
        raise ValueError("time budget must be positive finite seconds")
    if type(inputs.budget_tenths) is not int or inputs.budget_tenths < 0:
        raise ValueError("budget must be nonnegative integer tenths")
    if not isinstance(inputs.season_id, str) or not inputs.season_id:
        raise ValueError("season ID is required")
    inputs = replace(inputs, players=tuple(inputs.players), locked_ids=tuple(inputs.locked_ids),
                     excluded_ids=tuple(inputs.excluded_ids))
    for p in inputs.players:
        validate_candidate(p)
    players = {p.player_id: p for p in inputs.players}
    if len(players) != len(inputs.players):
        raise ValueError("duplicate candidate IDs")
    for ids in (inputs.locked_ids, inputs.excluded_ids):
        if any(type(i) is not int or i not in players for i in ids) or len(set(ids)) != len(ids):
            raise ValueError("invalid lock/exclusion IDs")
    if set(inputs.locked_ids) & set(inputs.excluded_ids):
        raise ValueError("lock/exclude conflict")
    active, exclusions = [], []
    for p in sorted(inputs.players, key=lambda p: p.player_id):
        reasons = purchase_exclusion_reasons(p, inputs.season_id)
        if reasons and p.player_id in inputs.locked_ids:
            raise ValueError("locked candidate is not purchase eligible")
        if not reasons:
            active.append(p)
        if p.player_id in inputs.excluded_ids:
            reasons.append("user_excluded")
        if reasons:
            exclusions.append(CandidateExclusion(p.player_id, tuple(reasons)))
    return inputs, tuple(active), tuple(exclusions)


def _build_simulator_model(inputs, players):
    problem, x, y, c, score = build_squad_model(players, "simulator")
    cost = pulp.lpSum(p.current_price_tenths * x[p.player_id] for p in players)
    problem += cost <= inputs.budget_tenths, "simulator_budget"
    add_selection_constraints(problem, x, players, inputs.locked_ids, inputs.excluded_ids)
    return problem, x, y, c, score, cost


def _solve_simulator_worker(request):
    data = request["inputs"]
    inputs = SimulatorInputs(**{**data, "players": tuple(SimulatorPlayer(**p) for p in data["players"])})
    players = tuple(SimulatorPlayer(**p) for p in request["active_players"])
    problem, x, y, c, score, cost = _build_simulator_model(inputs, players)
    if not runtime._numeric_export_is_exact(problem):
        return {"failure": "unsafe_numeric_range"}
    remaining = request["deadline"] - time.monotonic()
    if remaining <= 0:
        return {"problem_status": 0, "solution_status": 0, "timed_out": True}
    solver = runtime._CBC(msg=False, timeLimit=remaining, timeMode="elapsed", gapRel=0, gapAbs=0,
                          options=["randomSeed 1", "randomCbcSeed 1"])
    solver.tmpDir = request["scratch"]
    if not solver.available():
        return {"failure": "solver_unavailable"}
    problem.solve(solver)
    def value(expression):
        return pulp.value(expression) if any(expression.values()) else expression.constant
    return {"problem_status": problem.status, "solution_status": problem.sol_status,
            "timed_out": solver.stopped_on_time,
            "x": [x[p.player_id].value() for p in players],
            "y": [y[p.player_id].value() for p in players],
            "c": [c[p.player_id].value() for p in players],
            "objective": value(score), "cost": value(cost)}


def _decode_solution(inputs, players, raw):
    xs = runtime._binary_values(raw["x"], len(players))
    ys = runtime._binary_values(raw["y"], len(players))
    cs = runtime._binary_values(raw["c"], len(players))
    if any((y or c) and not x for x, y, c in zip(xs, ys, cs, strict=True)):
        raise ValueError("unselected starting or captain decision")
    selected = tuple(p for p, x in zip(players, xs, strict=True) if x)
    lineup = runtime._read_solution(tuple(p.lineup_player() for p in selected), {
        "y": [y for x, y in zip(xs, ys, strict=True) if x],
        "c": [c for x, c in zip(xs, cs, strict=True) if x], "objective": raw["objective"]})
    cost = integer_value(raw["cost"])
    solution = SimulatorSolution(tuple(p.player_id for p in selected), lineup, cost, inputs.budget_tenths-cost)
    validate_simulator_solution(inputs, solution)
    return solution


def solve_simulator(inputs: SimulatorInputs, time_budget_seconds: float) -> SimulatorResult:
    started = time.monotonic()
    inputs, players, exclusions = _prepare(inputs, time_budget_seconds)
    deadline = started + time_budget_seconds
    eligible = sum(p.player_id not in inputs.excluded_ids for p in players)
    def result(status, solution=None, ps=None, ss=None, reason=None):
        return SimulatorResult(status, solution, ps, ss, reason, inputs.budget_tenths,
            inputs.budget_tenths == 1000, eligible, exclusions, time_budget_seconds, time.monotonic()-started)
    # Bound integers before any floating-point model assembly, then check the
    # assembled budget RHS/coefficients in the worker against the pinned format.
    if inputs.budget_tenths + sum(abs(p.score_m)*2 + p.current_price_tenths for p in players) > 2**53-1:
        return result("solver_failure", reason="unsafe_numeric_range")
    try:
        raw = runtime._run_problem({"mode": "simulator", "inputs": asdict(inputs),
            "active_players": [asdict(p) for p in players]}, deadline)
        if "failure" in raw:
            return result("solver_failure", reason=raw["failure"])
        ps, ss = raw["problem_status"], raw["solution_status"]
        status = runtime._status(ps, ss, raw.get("timed_out", False))
        reason = runtime._status_reason(raw, status)
        solution = None
        if status in ("optimal", "feasible_unproven"):
            try:
                solution = _decode_solution(inputs, players, raw)
            except (ValueError, KeyError, TypeError, OverflowError, StopIteration):
                return result("solver_failure", ps=ps, ss=ss, reason="invalid_solution")
        elif status == "infeasible":
            reason = "constraints_infeasible"
        return result(status, solution, ps, ss, reason)
    except (OSError, ValueError, TypeError, KeyError):
        return result("solver_failure", reason="worker_failure")
