"""Synthetic pools with independent choices at every position, without locks."""
from dataclasses import replace
import random

from fpl_optimizer.schemas.simulator import SimulatorInputs, SimulatorPlayer


def full_pool():
    positions = ['GK']*3 + ['DEF']*6 + ['MID']*6 + ['FWD']*4
    return SimulatorInputs(tuple(
        SimulatorPlayer(i, pos, (i-1)//3+1, 1000+i, 50, 'test-season', True, True, False, True)
        for i, pos in enumerate(positions, 1)), 'test-season')


def representative_inputs(seed):
    rng = random.Random(3400+seed)
    clubs = [1]*4 + [club for club in range(2, 7) for _ in range(3)]
    rng.shuffle(clubs)
    players = tuple(replace(p, club_id=club, current_price_tenths=rng.randint(35, 80),
        score_m=rng.choice([-1000, 0, 1000]) if seed % 3 == 0 else rng.randint(-3000, 12000),
        appearance_probability=rng.choice([None, 0, .5, 1]))
        for p, club in zip(full_pool().players, clubs, strict=True))
    # A positional cost lower bound, independent of the exhaustive oracle.
    cheapest = sum(sum(sorted(p.current_price_tenths for p in players if p.position == pos)[:n])
                   for pos, n in (('GK', 2), ('DEF', 5), ('MID', 5), ('FWD', 3)))
    return replace(full_pool(), players=players, budget_tenths=cheapest+[-1, 0, 1, 30, 150][seed % 5])
