"""Focused regression checks from the simulator's independent review."""
from collections import Counter
from dataclasses import replace

import pytest

from fpl_optimizer.schemas.simulator import SimulatorResult
from fpl_optimizer.services import optimization_engine as runtime
from fpl_optimizer.services.simulator_validation import validate_simulator_solution
from simulator_oracle import exhaustive_full_simulator, exhaustive_simulator
from simulator_review_cases import full_pool, representative_inputs
from test_simulator_optimization import inputs, player_change, raw_solve


def test_simulator_result_rejects_hypothetical_false():
    with pytest.raises(ValueError, match="simulator results must be hypothetical"):
        SimulatorResult(
            status="timeout_no_solution",
            solution=None,
            problem_status=0,
            solution_status=0,
            reason="time_limit",
            budget_tenths=1000,
            budget_is_default=True,
            eligible_candidate_count=15,
            excluded_candidates=(),
            time_budget_seconds=1,
            elapsed_seconds=1,
            hypothetical=False,
        )


def test_full_oracle_enumerates_squads_lineups_and_captains():
    request = full_pool()
    stats = {}
    assert exhaustive_full_simulator(request, statistics=stats) == exhaustive_simulator(request)
    assert stats == dict(position_valid_squads=432, feasible_squads=432,
                         distinct_lineups=18810, captain_evaluations=206910)
    for seed in range(200):
        request = representative_inputs(seed)
        assert not request.locked_ids and not request.excluded_ids
        assert Counter(p.position for p in request.players) == dict(GK=3, DEF=6, MID=6, FWD=4)
        assert max(Counter(p.club_id for p in request.players).values()) == 4
        for position in ('MID', 'FWD'):
            candidates = [p for p in request.players if p.position == position]
            assert len({p.club_id for p in candidates}) > 1
    assert len({p.score_m for p in representative_inputs(0).players}) < 19  # tied scores
    assert representative_inputs(0).budget_tenths < sum(
        sum(sorted(p.current_price_tenths for p in representative_inputs(0).players if p.position == pos)[:n])
        for pos, n in (('GK', 2), ('DEF', 5), ('MID', 5), ('FWD', 3)))


@pytest.mark.parametrize('field', ['current_price_tenths', 'score_m'])
def test_parent_numeric_precheck_includes_excluded_eligible_player(monkeypatch, field):
    request = replace(player_change(inputs(), 17, **{field: 10**13+1}), excluded_ids=(17,))
    # Cross only the parent's aggregate bound; the worker is a probe, so its
    # separate MPS export check cannot make a missing parent guard pass.
    magnitude = sum(2*abs(p.score_m)+p.current_price_tenths for p in request.players)
    request = replace(request, budget_tenths=2**53-magnitude)
    calls = []
    def worker(*args):
        calls.append(args)
        return {'failure': 'probe_worker'}
    monkeypatch.setattr(runtime, '_run_problem', worker)
    result = runtime.solve_simulator(request, 1)
    assert (result.status, result.reason, result.solution) == ('solver_failure', 'unsafe_numeric_range', None)
    assert calls == []
    result = runtime.solve_simulator(replace(request, budget_tenths=request.budget_tenths-1), 1)
    assert result.reason == 'probe_worker' and len(calls) == 1
    assert 17 in {p['player_id'] for p in calls[0][0]['active_players']}


@pytest.fixture(scope='module')
def zero_solution():
    request = replace(inputs(), budget_tenths=0, locked_ids=(1,),
                      players=tuple(replace(p, score_m=0, current_price_tenths=0) for p in inputs().players))
    solution = runtime.solve_simulator(request, 5).solution
    assert solution is not None and 1 in solution.squad
    return request, solution


@pytest.mark.parametrize('kind', ['bool', 'float'])
@pytest.mark.parametrize('field', ['squad_id', 'total_cost_tenths', 'remaining_budget_tenths', 'score_units'])
def test_validator_rejects_numerically_equal_noninteger(zero_solution, field, kind):
    request, solution = zero_solution
    value = (True if kind == 'bool' else 1.0) if field == 'squad_id' else (False if kind == 'bool' else 0.0)
    if field == 'squad_id':
        solution = replace(solution, squad=tuple(value if i == 1 else i for i in solution.squad))
    elif field == 'score_units':
        solution = replace(solution, lineup=replace(solution.lineup, score_units=value))
    else:
        solution = replace(solution, **{field: value})
    with pytest.raises(ValueError):
        validate_simulator_solution(request, solution)


def test_unlocked_club_cap_forces_score_tradeoff():
    request = full_pool()
    stars = {4: 10000, 5: 9000, 10: 8000, 16: 7000}
    others = [p.player_id for p in request.players if p.player_id not in stars]
    request = replace(request, players=tuple(replace(p, score_m=stars.get(p.player_id, 1000),
        club_id=1 if p.player_id in stars else 2+others.index(p.player_id)//3) for p in request.players))
    relaxed = player_change(request, 16, club_id=99)
    assert not request.locked_ids and not request.excluded_ids
    capped = runtime.solve_simulator(request, 5)
    uncapped = runtime.solve_simulator(relaxed, 5)
    assert capped.status == uncapped.status == 'optimal'
    assert capped.solution.score_units == exhaustive_full_simulator(request) == 45000
    assert uncapped.solution.score_units == exhaustive_full_simulator(relaxed) == 51000
    assert len(set(capped.solution.squad) & stars.keys()) == 3


@pytest.mark.parametrize('edge', ['not_inputs', 'bool_lock', 'bool_price', 'bool_appearance', 'negative_infinity'])
def test_additional_input_rejections(monkeypatch, edge):
    request = inputs()
    if edge == 'not_inputs': request = 'not_inputs'
    elif edge == 'bool_lock': request = replace(request, locked_ids=(True,))
    elif edge == 'bool_price': request = player_change(request, 1, current_price_tenths=True)
    elif edge == 'bool_appearance': request = player_change(request, 1, appearance_probability=False)
    else: request = player_change(request, 1, appearance_probability=float('-inf'))
    monkeypatch.setattr(runtime, '_run_problem', lambda *args: {'failure': 'unexpected_worker'})
    with pytest.raises(ValueError):
        runtime.solve_simulator(request, 1)


@pytest.fixture(scope='module')
def raw_valid_review(tmp_path_factory):
    return raw_solve(inputs(), tmp_path_factory.mktemp('simulator-review'))


@pytest.mark.parametrize('ps,ss,timed,status', [
    (1, 2, True, 'feasible_unproven'), (0, 0, True, 'timeout_no_solution'), (-3, 0, False, 'solver_failure'),
])
def test_nonoptimal_results_keep_hypothetical_metadata(monkeypatch, raw_valid_review, ps, ss, timed, status):
    raw = {**raw_valid_review, 'problem_status': ps, 'solution_status': ss, 'timed_out': timed}
    monkeypatch.setattr(runtime, '_run_problem', lambda *args: raw)
    result = runtime.solve_simulator(inputs(), 1)
    assert result.status == status
    assert (result.solution is not None) == (status == 'feasible_unproven')
    assert result.hypothetical is True
    assert result.fewer_transfers_stage == 'not_applicable'
    assert result.bench_bank_stages == 'not_enabled'
