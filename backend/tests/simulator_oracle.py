"""Exhaustive simulator reference; no production preparation/model/validator imports."""
from collections import Counter
from functools import lru_cache
from itertools import combinations, product
from lineup_oracle import exhaustive_lineup_score


def exhaustive_simulator(inputs):
    eligible = [p for p in inputs.players if p.season_id == inputs.season_id and p.can_select
                and p.can_transact and not p.removed and p.score_m is not None and p.availability_resolved]
    best = None
    for squad in combinations(eligible, 15):
        ids = {p.player_id for p in squad}
        if not set(inputs.locked_ids) <= ids or set(inputs.excluded_ids) & ids:
            continue
        if Counter(p.position for p in squad) != {"GK": 2, "DEF": 5, "MID": 5, "FWD": 3}:
            continue
        if max(Counter(p.club_id for p in squad).values()) > 3:
            continue
        if sum(p.current_price_tenths for p in squad) > inputs.budget_tenths:
            continue
        score = exhaustive_lineup_score(squad)
        if best is None or score > best:
            best = score
    return best


# Only combinatorial topology is cached: each call rechecks its own eligibility,
# preferences, clubs, prices, budget and scores. A shared XI has the same score
# in every containing squad because the stated objective has no bench term.
@lru_cache(maxsize=4)
def _full_topology(positions):
    by_pos = {pos: tuple(i for i,p in enumerate(positions) if p == pos)
              for pos in ('GK','DEF','MID','FWD')}
    squad_choices = [tuple(combinations(by_pos[pos],n))
                     for pos,n in (('GK',2),('DEF',5),('MID',5),('FWD',3))]
    squads, lineups, index = [], [], {}
    for groups in product(*squad_choices):
        squad = tuple(i for group in groups for i in group)
        xi_indices = []
        for defenders in range(3,6):
            for midfielders in range(2,6):
                forwards = 10-defenders-midfielders
                if not 1 <= forwards <= 3:
                    continue
                for xi_groups in product(combinations(groups[0],1), combinations(groups[1],defenders),
                                         combinations(groups[2],midfielders), combinations(groups[3],forwards)):
                    xi = tuple(i for group in xi_groups for i in group)
                    if xi not in index:
                        index[xi] = len(lineups)
                        lineups.append(xi)
                    xi_indices.append(index[xi])
        squads.append((squad,tuple(xi_indices)))
    return tuple(squads),tuple(lineups)


def exhaustive_full_simulator(inputs, *, statistics=None):
    """Enumerate all squads/XIs/captains; reuse identical XI evaluations only."""
    players = tuple(sorted((p for p in inputs.players if p.season_id == inputs.season_id
        and p.can_select and p.can_transact and not p.removed and p.score_m is not None
        and p.availability_resolved), key=lambda p:p.player_id))
    squads,lineups = _full_topology(tuple(p.position for p in players))
    scores = [p.score_m for p in players]
    xi_scores = {}
    best = None
    feasible_squads = captain_evaluations = 0
    for squad,xi_indices in squads:
        ids = {players[i].player_id for i in squad}
        if not set(inputs.locked_ids) <= ids or set(inputs.excluded_ids) & ids:
            continue
        if max(Counter(players[i].club_id for i in squad).values()) > 3:
            continue
        if sum(players[i].current_price_tenths for i in squad) > inputs.budget_tenths:
            continue
        feasible_squads += 1
        for xi_index in xi_indices:
            if xi_index not in xi_scores:
                xi = lineups[xi_index]
                base = sum(scores[i] for i in xi)
                local_best = None
                for captain in xi:
                    candidate = base + scores[captain]
                    captain_evaluations += 1
                    if local_best is None or candidate > local_best:
                        local_best = candidate
                xi_scores[xi_index] = local_best
            score = xi_scores[xi_index]
            if best is None or score > best:
                best = score
    if statistics is not None:
        statistics.update(position_valid_squads=len(squads), feasible_squads=feasible_squads,
            distinct_lineups=len(xi_scores), captain_evaluations=captain_evaluations)
    return best
