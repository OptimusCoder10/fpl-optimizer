"""Exhaustive simulator reference; no production preparation/model/validator imports."""
from collections import Counter
from itertools import combinations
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
