"""Shared pure candidate checks and squad/XI/captain model pieces.

No ownership or financial assumptions: each scenario supplies those separately.
"""
import math
import pulp
from fpl_optimizer.schemas.transfers import TransferPlayer


def validate_candidate(p):
    if not isinstance(p, TransferPlayer):
        raise ValueError("expected TransferPlayer")
    if type(p.player_id) is not int or p.player_id <= 0 or type(p.club_id) is not int or p.club_id <= 0:
        raise ValueError("player and club IDs must be positive integers")
    if p.position not in ("GK", "DEF", "MID", "FWD"):
        raise ValueError("invalid position")
    if p.score_m is not None and type(p.score_m) is not int:
        raise ValueError("M must be an integer or unavailable")
    if type(p.current_price_tenths) is not int or p.current_price_tenths < 0:
        raise ValueError("current prices must be nonnegative integer tenths")
    if not isinstance(p.season_id, str) or not p.season_id:
        raise ValueError("player season is required")
    if any(type(v) is not bool for v in (p.can_select, p.can_transact, p.removed, p.availability_resolved)):
        raise ValueError("eligibility decisions must be explicit booleans")
    a = p.appearance_probability
    if a is not None and (type(a) not in (int, float) or not 0 <= a <= 1):
        raise ValueError("invalid appearance probability")


def purchase_exclusion_reasons(p, season_id):
    reasons = []
    for failed, reason in (
        (p.season_id != season_id, "wrong_season"),
        (not p.can_select, "cannot_select"), (not p.can_transact, "cannot_transact"),
        (p.removed, "removed"), (p.score_m is None, "missing_prediction"),
        (not p.availability_resolved, "unresolved_availability"),
    ):
        if failed:
            reasons.append(reason)
    return reasons


def build_squad_model(players, name, sense=pulp.LpMaximize):
    problem = pulp.LpProblem(name, sense)
    x = {p.player_id: pulp.LpVariable(f"x_{p.player_id}", cat="Binary") for p in players}
    y = {p.player_id: pulp.LpVariable(f"y_{p.player_id}", cat="Binary") for p in players}
    c = {p.player_id: pulp.LpVariable(f"c_{p.player_id}", cat="Binary") for p in players}
    score = pulp.lpSum(p.score_m * (y[p.player_id] + c[p.player_id]) for p in players)
    problem += score
    problem += pulp.lpSum(x.values()) == 15, "squad_count"
    for pos, count in (("GK", 2), ("DEF", 5), ("MID", 5), ("FWD", 3)):
        problem += pulp.lpSum(x[p.player_id] for p in players if p.position == pos) == count, f"squad_{pos}"
    problem += pulp.lpSum(y.values()) == 11, "xi_count"
    by_pos = {pos: pulp.lpSum(y[p.player_id] for p in players if p.position == pos)
              for pos in ("GK", "DEF", "MID", "FWD")}
    problem += by_pos["GK"] == 1, "gk_count"
    problem += by_pos["DEF"] >= 3, "def_min"
    problem += by_pos["DEF"] <= 5, "def_max"
    problem += by_pos["MID"] >= 2, "mid_min"
    problem += by_pos["MID"] <= 5, "mid_max"
    problem += by_pos["FWD"] >= 1, "fwd_min"
    problem += by_pos["FWD"] <= 3, "fwd_max"
    problem += pulp.lpSum(c.values()) == 1, "captain_count"
    for i in x:
        problem += y[i] <= x[i], f"starter_owned_{i}"
        problem += c[i] <= y[i], f"captain_starts_{i}"
    return problem, x, y, c, score


def add_selection_constraints(problem, x, players, locked_ids, excluded_ids):
    for club in sorted({p.club_id for p in players}):
        problem += pulp.lpSum(x[p.player_id] for p in players if p.club_id == club) <= 3, f"club_{club}"
    for i in locked_ids:
        problem += x[i] == 1, f"lock_{i}"
    for i in set(excluded_ids) & x.keys():
        problem += x[i] == 0, f"exclude_{i}"


def integer_value(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value != int(value):
        raise ValueError("invalid integer solver value")
    return int(value)
