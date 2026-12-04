"""Run with the project's Python on Linux. Writes synthetic observations to sibling extras."""
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import math
from multiprocessing import get_context
import os
from pathlib import Path
import random
import resource
from statistics import median
import time

from fpl_optimizer.schemas.simulator import SimulatorInputs
from fpl_optimizer.schemas.transfers import OwnedPlayer, TransferInputs, TransferPlayer
from fpl_optimizer.services.optimization_engine import solve_lineup, solve_simulator, solve_transfers
from fpl_optimizer.services.optimization_validation import validate_lineup_solution
from fpl_optimizer.services.simulator_validation import validate_simulator_solution
from fpl_optimizer.services.transfer_validation import validate_hit_comparison, validate_transfer_solution


# Hit is enabled in every transfer call. Match both F5 requests on identical data.
SCENARIOS = (
    ('lineup', 0, 10), ('transfers', 1, 10), ('transfers', 2, 10),
    ('transfers', 5, 10), ('transfers', 5, 60),
    ('simulator', 1000, 10), ('simulator', 700, 10),
)


def generate(seed):
    rng = random.Random(seed)
    positions = ['GK'] * 75 + ['DEF'] * 230 + ['MID'] * 250 + ['FWD'] * 120
    # Spread positions evenly across clubs, randomizing which clubs get the extras.
    clubs = list(range(1, 21))
    rng.shuffle(clubs)
    unavailable = set(rng.sample(range(675), 34))
    players = []
    for i, pos in enumerate(positions):
        quality = rng.betavariate(1, 3)
        price = min(145, max(40, round(40 + 105 * quality + rng.gauss(0, 5))))
        appearance = rng.betavariate(1, 2)
        m = round(1000 * (appearance ** 2 * (2 + 10 * quality) + rng.gauss(0, .15)))
        players.append(TransferPlayer(i + 1, pos, clubs[i % 20], m, price, 'synthetic',
                                      i not in unavailable, True, False, True, appearance))
    # Sample affordable legal ownership without sorting by predicted points.
    while True:
        squad = []
        for pos, n in [('GK', 2), ('DEF', 5), ('MID', 5), ('FWD', 3)]:
            squad.extend(rng.sample([p for p in players if p.position == pos and p.can_select], n))
        cost = sum(p.current_price_tenths for p in squad)
        if cost <= 1000 and max(Counter(p.club_id for p in squad).values()) <= 3:
            break
    owned = tuple(OwnedPlayer(p.player_id, p.current_price_tenths) for p in squad)
    return TransferInputs(tuple(players), owned, 'synthetic', 1000-cost, 1, 0)


def measure(seed, mode, setting, budget):
    pool = generate(seed)
    if mode == 'lineup':
        owned = {p.player_id for p in pool.owned}
        request = tuple(p.lineup_player() for p in pool.players if p.player_id in owned)
        solve = solve_lineup
    elif mode == 'simulator':
        request = SimulatorInputs(pool.players, pool.season_id, setting)
        solve = solve_simulator
    else:
        request = replace(pool, free_transfers=setting)
        solve = solve_transfers
    kwargs = {'include_hit': True} if mode == 'transfers' else {}
    started = time.perf_counter()
    result = solve(request, budget, **kwargs)
    elapsed = time.perf_counter() - started
    # Each case has a fresh caller. Linux reports the maximum individual RSS
    # of its reaped children (including propagated child usage), in KiB.
    peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    row = dict(seed=seed, mode=mode, setting=setting, budget=budget, seconds=elapsed,
               peak_child_kib=peak, status=result.status, stages={}, validated=[], result=asdict(result))
    try:
        if mode == 'transfers':
            stages = [('hold', result.hold_primary), ('free', result.transfer_primary),
                      ('hit', result.hit.primary), ('fewer', result.fewer_transfers)]
            for name, stage in stages:
                row['stages'][name] = stage.status
                if stage.solution is not None:
                    fixed = result.transfer_primary.solution.lineup.score_units if name == 'fewer' else None
                    scenario = name if name in ('hold', 'hit') else 'transfers'
                    validate_transfer_solution(request, stage.solution, scenario=scenario, fixed_score=fixed)
                    row['validated'].append(name)
            validate_hit_comparison(request, result.hit, result.hold_primary, result.transfer_primary,
                                    result.solution, result.primary_proven)
            if result.solution is not None:
                validate_transfer_solution(request, result.solution, scenario=result.selected_scenario)
                row['validated'].append('selected')
        elif result.solution is not None:
            validator = validate_lineup_solution if mode == 'lineup' else validate_simulator_solution
            validator(request, result.solution)
            row['validated'].append('selected')
    except ValueError as exc:
        row['finding'] = f'validator rejected result: {exc}'
    for name, status in [('overall', result.status), *row['stages'].items()]:
        if status != 'optimal':
            row.setdefault('finding', f'{name}: {status}')
    return row


def worker(sender, args):
    with sender:
        sender.send(measure(*args))


def isolated_case(args):
    ctx = get_context('fork')
    reader, writer = ctx.Pipe(duplex=False)
    process = ctx.Process(target=worker, args=(writer, args))
    process.start()
    writer.close()
    try:
        with reader:
            return reader.recv()
    finally:
        process.join()


def summarize(rows):
    summary = {}
    for mode, setting, budget in SCENARIOS:
        cases = [r for r in rows if (r['mode'], r['setting'], r['budget']) == (mode, setting, budget)]
        if not cases:
            continue
        times = sorted(r['seconds'] for r in cases)
        summary[f'{mode}-{setting}-{budget}'] = dict(
            n=len(times), minimum=min(times), median=median(times), p95=times[math.ceil(.95*len(times))-1],
            maximum=max(times), peak_child_kib=max(r['peak_child_kib'] for r in cases),
            statuses=Counter(r['status'] for r in cases),
            fewer=Counter(r['stages']['fewer'] for r in cases if 'fewer' in r['stages']))
    return summary


def main():
    folder = Path(__file__).resolve().parents[3] / 'fpl-optimizer(extra)' / 'fpl-benchmark-reports'
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    path = folder / f'optimizer-scale-{stamp}.json'
    rows = []
    report = dict(logical_cpus=len(os.sched_getaffinity(0)),
                  memory_bytes=os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE'),
                  rows=rows, matched_f5={})
    print(path.name, flush=True)
    for seed in range(20):
        for mode, setting, budget in SCENARIOS:
            row = isolated_case((seed, mode, setting, budget))
            rows.append(row)
            if mode == 'transfers' and budget == 60:
                short = rows[-2]
                # Ignore timing metadata. Compare all selected/stage decisions, including ties.
                def decisions(r):
                    result = r['result']
                    return (r['status'], r['stages'], result['solution'], result['hit']['offered'],
                            [s['solution'] for s in (result['hold_primary'], result['transfer_primary'],
                                                     result['hit']['primary'], result['fewer_transfers'])])
                report['matched_f5'][seed] = decisions(short) == decisions(row)
                if short['status'] == row['status'] == 'optimal' and (
                    short['result']['solution']['lineup']['score_units'] !=
                    row['result']['solution']['lineup']['score_units']
                ):
                    row['finding'] = 'proven primary scores disagree'
            report['summary'] = summarize(rows)
            temp = path.with_suffix('.partial')
            temp.write_text(json.dumps(report, separators=(',', ':')))
            temp.replace(path)
            print(seed, mode, setting, budget, round(row['seconds'], 3), row.get('finding', 'optimal'), flush=True)
            if 'finding' in row:
                return


if __name__ == '__main__':
    main()
