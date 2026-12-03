"""Pure simulator proof: exact budgets, independent oracle, status and model guards."""
from collections import Counter
from dataclasses import asdict, fields, replace
from decimal import Decimal
import ast
import inspect
import json
import math
from pathlib import Path
import random
import statistics
import time
from types import SimpleNamespace

import pulp
import pytest

from fpl_optimizer.schemas.simulator import SimulatorInputs
from fpl_optimizer.services import optimization_engine as runtime
from fpl_optimizer.services import simulator_optimization as engine
from fpl_optimizer.services.simulator_validation import validate_simulator_solution
from simulator_oracle import exhaustive_simulator, exhaustive_full_simulator
from simulator_review_cases import representative_inputs
from test_transfer_optimization import inputs as transfer_inputs


def inputs():
    return SimulatorInputs(transfer_inputs().players,'test-season')


def player_change(request,target_id,**changes):
    return replace(request,players=tuple(replace(p,**changes) if p.player_id==target_id else p for p in request.players))


def solve(request):
    result=runtime.solve_simulator(request,5)
    expected=exhaustive_simulator(request)
    if expected is None:
        assert result.status == 'infeasible' and result.solution is None
        assert result.reason == 'constraints_infeasible'
    else:
        assert result.status == 'optimal', result
        validate_simulator_solution(request,result.solution)
        assert result.solution.score_units == expected
    return result


def raw_solve(request,tmp_path):
    prepared,players,_=engine._prepare(request,3)
    return engine._solve_simulator_worker(dict(inputs=asdict(prepared),active_players=[asdict(p) for p in players],
        scratch=str(tmp_path),deadline=time.monotonic()+3))


def test_default_budget_hypothetical_output_and_no_manager_state():
    request=inputs()
    assert request.budget_tenths == 1000
    assert {f.name for f in fields(request)} == {'players','season_id','budget_tenths','locked_ids','excluded_ids'}
    result=solve(request)
    assert result.hypothetical is True and result.budget_is_default is True
    assert result.budget_tenths == 1000 and result.solution.total_cost_tenths == 750
    assert result.solution.remaining_budget_tenths == 250
    assert result.solution.score_points == Decimal(result.solution.score_units)/1000
    assert len(result.solution.squad)==15 and len(result.solution.lineup.starting_xi)==11
    assert result.fewer_transfers_stage == 'not_applicable' and result.bench_bank_stages == 'not_enabled'


@pytest.mark.parametrize('budget,status',[(749,'infeasible'),(750,'optimal'),(751,'optimal'),(0,'infeasible'),(1000,'optimal')])
def test_budget_boundaries(budget,status):
    result=solve(replace(inputs(),budget_tenths=budget))
    assert result.status == status
    assert result.hypothetical and result.budget_is_default == (budget==1000)
    if result.solution:
        assert result.solution.total_cost_tenths == 750
        assert result.solution.remaining_budget_tenths == budget-750


def test_zero_cost_squad_with_zero_budget():
    request=replace(inputs(),budget_tenths=0,players=tuple(replace(p,current_price_tenths=0,score_m=0) for p in inputs().players))
    result=solve(request)
    assert result.solution.total_cost_tenths == result.solution.remaining_budget_tenths == 0
    assert result.solution.score_units == 0


@pytest.mark.parametrize('budget',[-1,True,1000.0,None,Decimal('1000')])
def test_reject_invalid_budget(budget):
    with pytest.raises(ValueError,match='integer tenths'):
        runtime.solve_simulator(replace(inputs(),budget_tenths=budget),1)


@pytest.mark.parametrize('budget',[0,-1,True,float('nan'),float('inf'),10**400])
def test_reject_invalid_time_budget(budget):
    with pytest.raises(ValueError,match='time budget'):
        runtime.solve_simulator(inputs(),budget)


@pytest.mark.parametrize('field,value', [('player_id',True),('club_id',0),('position','BAD'),('score_m',1.5),
    ('score_m',True),('current_price_tenths',-1),('current_price_tenths',1.0),('can_select',None),
    ('appearance_probability',float('nan')),('appearance_probability',1.1),('season_id','')])
def test_reject_malformed_candidate(field,value):
    with pytest.raises(ValueError):
        runtime.solve_simulator(player_change(inputs(),1,**{field:value}),1)


@pytest.mark.parametrize('change',[
    {'season_id':''},{'season_id':None},{'players':inputs().players+(inputs().players[0],)},
    {'locked_ids':(99,)},{'excluded_ids':(99,)},{'locked_ids':(1,1)}, {'excluded_ids':(True,)},
    {'locked_ids':(1,),'excluded_ids':(1,)},
])
def test_reject_bad_identity_or_preference(change):
    with pytest.raises(ValueError):
        runtime.solve_simulator(replace(inputs(),**change),1)


@pytest.mark.parametrize('field,value,reason',[
    ('season_id','old','wrong_season'),('can_select',False,'cannot_select'),
    ('can_transact',False,'cannot_transact'),('removed',True,'removed'),
    ('score_m',None,'missing_prediction'),('availability_resolved',False,'unresolved_availability'),
])
def test_every_selected_player_needs_purchase_eligibility(field,value,reason):
    request=player_change(inputs(),1,**{field:value})
    _,active,excluded=engine._prepare(request,3)
    assert 1 not in {p.player_id for p in active}, 'ineligible simulator candidate entered model'
    assert excluded[0].player_id == 1 and excluded[0].reasons == (reason,)
    result=solve(request)
    assert 1 not in result.solution.squad and result.eligible_candidate_count == 16
    with pytest.raises(ValueError,match='locked candidate'):
        runtime.solve_simulator(replace(request,locked_ids=(1,)),1)


def test_all_exclusion_reasons_reported_in_stable_order():
    request=player_change(inputs(),17,can_select=False,removed=True)
    result=solve(replace(request,excluded_ids=(17,)))
    assert result.excluded_candidates[0].reasons == ('cannot_select','removed','user_excluded')
    assert result.eligible_candidate_count == 16


def test_all_fifteen_locked_does_not_force_starts():
    request=replace(player_change(inputs(),2,score_m=-10000),locked_ids=tuple(range(1,16)))
    result=solve(request)
    assert result.solution.squad == tuple(range(1,16))
    assert 2 not in result.solution.lineup.starting_xi and result.solution.lineup.reserve_goalkeeper==2


@pytest.mark.parametrize('edge',['all_locked','all_excluded','empty_pool','few_candidates','too_few_defenders'])
def test_impossible_candidate_sets_are_infeasible(edge):
    request=inputs()
    if edge=='all_locked':request=replace(request,locked_ids=tuple(range(1,18)))
    elif edge=='all_excluded':request=replace(request,excluded_ids=tuple(range(1,18)))
    elif edge=='empty_pool':request=replace(request,players=())
    elif edge=='few_candidates':request=replace(request,players=request.players[:14])
    else:request=replace(request,players=tuple(p for p in request.players if p.position!='DEF' or p.player_id in (3,4,5,6)))
    result=solve(request)
    assert result.status == 'infeasible'
    if edge in ('all_excluded','empty_pool'):assert result.eligible_candidate_count == 0


def test_impossible_locked_club_and_budget_are_not_input_errors():
    club=player_change(inputs(),4,club_id=1)
    assert solve(replace(club,locked_ids=(1,2,3,4))).status == 'infeasible'
    assert solve(replace(inputs(),budget_tenths=749,locked_ids=tuple(range(1,16)))).status == 'infeasible'


def test_constraint_budget(tmp_path):
    raw=raw_solve(replace(inputs(),budget_tenths=749),tmp_path)
    assert raw['problem_status'] == -1, 'over-budget simulator squad must be infeasible'


def test_constraint_club(tmp_path):
    request=replace(player_change(inputs(),4,club_id=1),locked_ids=(1,2,3,4))
    assert raw_solve(request,tmp_path)['problem_status'] == -1, 'simulator has no inherited club exception'


def test_constraint_lock(tmp_path):
    request=replace(player_change(inputs(),16,current_price_tenths=900),locked_ids=(16,))
    assert raw_solve(request,tmp_path)['problem_status'] == -1, 'lock must remain in squad even when unaffordable'


def test_constraint_exclusion(tmp_path):
    request=replace(player_change(inputs(),17,score_m=10000),excluded_ids=(17,))
    assert raw_solve(request,tmp_path)['x'][16] == 0, 'excluded simulator player selected'


def test_constraint_xi_count(tmp_path):
    assert sum(raw_solve(inputs(),tmp_path)['y']) == 11


def test_constraint_gk_count(tmp_path):
    request=replace(inputs(),players=tuple(replace(p,score_m=50000 if p.position=='GK' else 1000) for p in inputs().players))
    raw=raw_solve(request,tmp_path)
    assert sum(y for p,y in zip(request.players,raw['y']) if p.position=='GK') == 1


def test_constraint_def_min(tmp_path):
    request=replace(inputs(),players=tuple(replace(p,score_m=-1000 if p.position=='DEF' else 1000) for p in inputs().players))
    raw=raw_solve(request,tmp_path)
    assert sum(y for p,y in zip(request.players,raw['y']) if p.position=='DEF') >= 3


def test_constraint_fwd_min(tmp_path):
    request=replace(inputs(),players=tuple(replace(p,score_m=-1000 if p.position=='FWD' else 1000) for p in inputs().players))
    raw=raw_solve(request,tmp_path)
    assert sum(y for p,y in zip(request.players,raw['y']) if p.position=='FWD') >= 1


def test_constraint_captain_count(tmp_path):
    assert sum(raw_solve(inputs(),tmp_path)['c']) == 1


def test_constraint_starter_selected():
    request=player_change(inputs(),17,score_m=10000)
    model,x,y,*_=engine._build_simulator_model(request,request.players)
    model += x[17] == 0
    model.solve(pulp.PULP_CBC_CMD(msg=False,timeLimit=2))
    assert y[17].value() == 0, 'unselected starter'


def test_constraint_captain_starts():
    request=player_change(inputs(),17,score_m=10000)
    model,x,y,c,*_=engine._build_simulator_model(request,request.players)
    model += y[17] == 0
    model.solve(pulp.PULP_CBC_CMD(msg=False,timeLimit=2))
    assert c[17].value() == 0, 'benched captain'


@pytest.mark.parametrize('name,pos,rhs,sense',[
    ('squad_count',None,15,0),('squad_GK','GK',2,0),('squad_DEF','DEF',5,0),
    ('squad_MID','MID',5,0),('squad_FWD','FWD',3,0),('def_max','DEF',5,-1),
    ('mid_min','MID',2,1),('mid_max','MID',5,-1),('fwd_max','FWD',3,-1),
])
def test_redundant_bounds_declared_algebra(name,pos,rhs,sense):
    # Squad total follows from positions; any one position count follows from
    # total plus the others. Upper bounds follow from y<=x and squad positions.
    # MID>=2 follows from XI=11, GK=1, DEF<=5 and FWD<=3.
    request=inputs()
    model,x,y,*_=engine._build_simulator_model(request,request.players)
    assert name in model.constraints, f'missing redundant bound: {name}'
    row=model.constraints[name]
    variables=x if name.startswith('squad') else y
    assert dict(row.items()) == {variables[p.player_id]:1 for p in request.players if pos is None or p.position==pos}
    assert (row.constant,row.sense)==(-rhs,sense)


@pytest.mark.parametrize('group',[1,2,3])
def test_binary_domains(group):
    model=engine._build_simulator_model(inputs(),inputs().players)
    assert all(v.isBinary() for v in model[group].values())


def test_primary_objective_has_no_cost_bench_or_other_terms():
    request=inputs()
    model,x,y,c,score,cost=engine._build_simulator_model(request,request.players)
    expected={v:p.score_m for p in request.players for v in (y[p.player_id],c[p.player_id])}
    assert dict(model.objective.items()) == expected
    assert model.sense == pulp.LpMaximize
    assert 'free_cap' not in model.constraints and 'ordinary_cap' not in model.constraints


@pytest.fixture(scope='module')
def raw_valid(tmp_path_factory):
    return raw_solve(inputs(),tmp_path_factory.mktemp('simulator'))


@pytest.mark.parametrize('ps,ss,timed,expected',[
    (1,1,False,'optimal'),(1,2,False,'feasible_unproven'),(0,1,False,'feasible_unproven'),
    (1,1,True,'feasible_unproven'),(-1,2,True,'feasible_unproven'),
    (-1,-1,True,'timeout_no_solution'),(0,0,True,'timeout_no_solution'),
    (-1,-1,False,'infeasible'),(-3,0,False,'solver_failure'),
])
def test_status_mapping(monkeypatch,raw_valid,ps,ss,timed,expected):
    raw={**raw_valid,'problem_status':ps,'solution_status':ss,'timed_out':timed}
    monkeypatch.setattr(runtime,'_run_problem',lambda *a:raw)
    result=runtime.solve_simulator(inputs(),2)
    assert result.status == expected
    assert (result.problem_status,result.solution_status)==(ps,ss)
    assert (result.solution is not None)==(expected in ('optimal','feasible_unproven'))
    if timed and ps==-1:assert result.reason=='timeout_status_conflict'


@pytest.mark.parametrize('field',['x','y','c','objective','cost'])
def test_invalid_incumbent_discarded(monkeypatch,raw_valid,field):
    raw={k:v.copy() if isinstance(v,list) else v for k,v in raw_valid.items()}
    if field in ('x','y','c'):raw[field][0]=.5
    else:raw[field]+=1
    monkeypatch.setattr(runtime,'_run_problem',lambda *a:raw)
    result=runtime.solve_simulator(inputs(),2)
    assert (result.status,result.reason,result.solution)==('solver_failure','invalid_solution',None)


def test_one_shared_deadline_and_one_stage(monkeypatch):
    now=[100.0];deadlines=[]
    monkeypatch.setattr(engine,'time',SimpleNamespace(monotonic=lambda:now[0]))
    def work(request,deadline):
        assert request['mode']=='simulator'
        deadlines.append(deadline);now[0]=102.0
        return dict(problem_status=0,solution_status=0,timed_out=True)
    monkeypatch.setattr(runtime,'_run_problem',work)
    result=runtime.solve_simulator(inputs(),2)
    assert deadlines==[102.0] and result.elapsed_seconds==2
    assert result.status=='timeout_no_solution'


def test_expired_budget_does_not_launch_worker(monkeypatch):
    monkeypatch.setattr(runtime.subprocess,'Popen',lambda *a,**kw:pytest.fail('expired budget launched worker'))
    result=runtime.solve_simulator(inputs(),1e-12)
    assert result.status=='timeout_no_solution' and result.solution is None


def test_worker_failure_and_missing_solver(monkeypatch,tmp_path):
    monkeypatch.setattr(runtime,'_CBC',lambda **kw:SimpleNamespace(available=lambda:False))
    assert raw_solve(inputs(),tmp_path)=={'failure':'solver_unavailable'}
    def broken(*args):raise OSError('synthetic worker failure')
    monkeypatch.setattr(runtime,'_run_problem',broken)
    result=runtime.solve_simulator(inputs(),1)
    assert result.status=='solver_failure' and result.reason=='worker_failure'


@pytest.mark.parametrize('place',['budget','price','score'])
def test_numeric_export_guard_covers_budget_expression(place):
    request=inputs()
    if place=='budget':request=replace(request,budget_tenths=10**13+1)
    elif place=='price':request=player_change(request,17,current_price_tenths=10**13+1)
    else:request=player_change(request,17,score_m=10**13+1)
    result=runtime.solve_simulator(request,3)
    assert (result.status,result.reason,result.solution)==('solver_failure','unsafe_numeric_range',None)


def test_large_exact_budget_and_unsafe_double_range():
    assert solve(replace(inputs(),budget_tenths=10**13)).status=='optimal'
    result=runtime.solve_simulator(replace(inputs(),budget_tenths=2**53),2)
    assert result.status=='solver_failure' and result.reason=='unsafe_numeric_range'


@pytest.mark.parametrize('scores',[[0]*17,[-1000]*17,list(range(-8,9))])
def test_zero_negative_and_tied_scores(scores):
    solve(replace(inputs(),players=tuple(replace(p,score_m=s) for p,s in zip(inputs().players,scores))))


def test_determinism_including_vice_and_bench():
    request=replace(inputs(),players=tuple(replace(p,score_m=1000,appearance_probability=None if p.player_id%2 else .5) for p in inputs().players))
    first=solve(request)
    for seed in range(3):
        players=list(request.players);random.Random(seed).shuffle(players)
        assert solve(replace(request,players=tuple(players))).solution==first.solution


def test_validator_and_oracle_are_independent():
    from fpl_optimizer.services import simulator_validation
    import simulator_oracle
    for module in (simulator_validation,simulator_oracle):
        imports=[ast.unparse(n) for n in ast.walk(ast.parse(inspect.getsource(module))) if isinstance(n,(ast.Import,ast.ImportFrom))]
        assert not any(any(word in node for word in ('optimization_engine','simulator_optimization','optimization_common','pulp')) for node in imports)


@pytest.fixture(scope='module')
def simulator_timings():
    samples=[]
    yield samples
    if samples:
        def summary(values):
            ordered=sorted(values)
            return dict(cases=len(values),minimum=min(values),median=statistics.median(values),
                        p95=ordered[math.ceil(.95*len(values))-1],maximum=max(values),total=sum(values))
        data=dict(solver=summary([v[0] for v in samples]),oracle=summary([v[1] for v in samples]))
        Path('/tmp/simulator-timings.json').write_text(json.dumps(data))
        print('\nSIMULATOR_TIMINGS '+json.dumps(data))



@pytest.mark.parametrize('seed',range(200))
def test_seeded_simulator_matches_exhaustive(seed,simulator_timings):
    request=representative_inputs(seed)
    started=time.perf_counter()
    expected=exhaustive_full_simulator(request)
    oracle_seconds=time.perf_counter()-started
    result=runtime.solve_simulator(request,5)
    simulator_timings.append((result.elapsed_seconds,oracle_seconds))
    if expected is None:
        assert result.status == 'infeasible' and result.solution is None
    else:
        assert result.status == 'optimal', result
        validate_simulator_solution(request,result.solution)
        assert result.solution.score_units == expected
    assert result.hypothetical and result.budget_is_default==(request.budget_tenths==1000)



@pytest.fixture(scope='module')
def valid_solution():
    return runtime.solve_simulator(inputs(),5).solution


@pytest.mark.parametrize('change',[
    'membership','positions','club','lock','exclude','cost','remaining','budget',
    'objective','xi','captain','bench',
])
def test_independent_validator_rejects_corruption(valid_solution,change):
    request=inputs();solution=valid_solution
    selected=solution.squad[0]
    if change=='membership':solution=replace(solution,squad=(999,*solution.squad[1:]))
    elif change=='positions':request=player_change(request,selected,position='FWD' if request.players[selected-1].position!='FWD' else 'GK')
    elif change=='club':request=replace(request,players=tuple(replace(p,club_id=1) for p in request.players))
    elif change=='lock':request=replace(request,locked_ids=(next(p.player_id for p in request.players if p.player_id not in solution.squad),))
    elif change=='exclude':request=replace(request,excluded_ids=(selected,))
    elif change=='cost':solution=replace(solution,total_cost_tenths=solution.total_cost_tenths+1)
    elif change=='remaining':solution=replace(solution,remaining_budget_tenths=solution.remaining_budget_tenths+1)
    elif change=='budget':
        request=replace(request,budget_tenths=solution.total_cost_tenths-1)
        solution=replace(solution,remaining_budget_tenths=-1)
    elif change=='objective':solution=replace(solution,lineup=replace(solution.lineup,score_units=solution.score_units+1))
    elif change=='xi':solution=replace(solution,lineup=replace(solution.lineup,starting_xi=solution.lineup.starting_xi[:-1]))
    elif change=='captain':solution=replace(solution,lineup=replace(solution.lineup,captain=solution.lineup.reserve_goalkeeper))
    else:solution=replace(solution,lineup=replace(solution.lineup,outfield_bench=()))
    with pytest.raises(ValueError):
        validate_simulator_solution(request,solution)


@pytest.mark.parametrize('field,value',[
    ('season_id','old'),('can_select',False),('can_transact',False),('removed',True),
    ('score_m',None),('availability_resolved',False),
])
def test_independent_eligibility_check(valid_solution,field,value):
    request=player_change(inputs(),valid_solution.squad[0],**{field:value})
    with pytest.raises(ValueError,match='ineligible simulator'):
        validate_simulator_solution(request,valid_solution)
