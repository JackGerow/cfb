#!/usr/bin/env python3
"""Project the spread, total, and moneyline for one day's college football games.

The board is game-level only. Player and team stats are used to build each
side's expected points, and then discarded. No player projections are written.

Expected points start from Sports Reference offensive and defensive SRS, which
are already schedule-adjusted point ratings. A game then moves off that base
for pace, yards per play, turnover pressure, special teams, and players who
are still out. Questionable and probable notes are ignored: the Covers report
is a season file, and those labels referred to games already played. Out and
IR players count only when the note says the absence is ongoing.

Fair moneylines are American odds with no sportsbook vig. Spread and total
are rounded to the half point.

Each run writes `data/processed/projections.csv` and a slate file the site
reads, `data/processed/slates/<date>.json`, then commits the raw tables and
those projections and pushes them to origin.

    python scripts/project_games.py
    python scripts/project_games.py --date 2026-12-05
    python scripts/project_games.py --no-push
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from statistics import mean, pstdev

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPTS_DIR.parent
RAW = REPO_ROOT / "data" / "raw"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "processed" / "projections.csv"

# How far a yards-per-play matchup can pull a rating that already includes results.
YPP_WEIGHT = 0.35
PACE_WEIGHT = 0.30
# Points already include a team's usual turnover and kicking results, so the
# matchup terms only get a fraction of a full point value.
TURNOVER_POINTS = 4.0
TURNOVER_WEIGHT = 0.25
SPECIAL_TEAMS_WEIGHT = 0.20
# Teammates absorb some of a missing skill player's production.
SKILL_KEPT = 0.55
SKILL_CAP = 4.0
QB_CAP = 10.0
OFFENSE_CAP = 10.0
DEFENSE_CAP = 3.0
MIN_SIGMA = 12.0

DEFENSE_POINTS = {
    "CB": 0.70,
    "DB": 0.55,
    "S": 0.45,
    "LB": 0.50,
    "ILB": 0.50,
    "OLB": 0.50,
    "DL": 0.40,
    "DE": 0.45,
    "DT": 0.40,
    "NT": 0.35,
    "EDGE": 0.50,
}
OL_POSITIONS = {"OG", "OT", "C", "OL", "G", "T"}
SKILL_POSITIONS = {"RB", "WR", "TE", "FB", "HB"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
SEASON_RE = re.compile(
    r"remainder of the season|rest of the season|shut down|done for the season|"
    r"miss the remainder|out for the season|for the remainder",
    re.IGNORECASE,
)
ONGOING_RE = re.compile(r"no timetable|undetermined|extended period", re.IGNORECASE)

COLUMNS = [
    "Date",
    "Time",
    "Visitor",
    "Home",
    "Neutral",
    "Visitor Points",
    "Home Points",
    "Spread",
    "Total",
    "Visitor ML",
    "Home ML",
    "Notes",
]


@dataclass
class Team:
    school: str
    sid: str
    games: float
    points: float
    plays: float
    ypp: float
    ypp_allowed: float
    allowed: float
    giveaways: float
    takeaways: float
    special: float
    osrs: float
    dsrs: float
    srs: float
    wins: int
    losses: int
    conference: str


@dataclass
class Player:
    pid: str
    name: str
    team: str
    games: float = 0.0
    pass_att: float = 0.0
    pass_yds: float = 0.0
    pass_td: float = 0.0
    rush_yds: float = 0.0
    rec_yds: float = 0.0
    points: float = 0.0

    @property
    def value(self) -> float:
        return self.points + self.pass_yds * 0.05 + self.rush_yds * 0.02 + self.rec_yds * 0.02


@dataclass
class InjuryItem:
    name: str
    position: str
    offense: float = 0.0
    defense: float = 0.0


@dataclass
class TeamInjuries:
    offense: float = 0.0
    defense: float = 0.0
    items: list[InjuryItem] = field(default_factory=list)


@dataclass
class PointBuild:
    rating: float
    ypp: float
    pace: float
    turnovers: float
    special: float
    injuries: float
    opponent_defense: float
    home_field: float
    points: float


@dataclass
class Game:
    when: date
    time: str
    time_sort: datetime
    visitor: str
    home: str
    neutral: bool
    visitor_points: int | None
    home_points: int | None

    @property
    def played(self) -> bool:
        if self.visitor_points is None or self.home_points is None:
            return False
        return not (self.visitor_points == 0 and self.home_points == 0)


def num(row: dict, key: str, default: float = 0.0) -> float:
    value = (row.get(key) or "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def name_parts(name: str) -> tuple[str, str]:
    cleaned = re.sub(r"[^a-z'\-\s]", " ", name.lower())
    parts = [part for part in cleaned.split() if part and part not in SUFFIXES]
    if len(parts) < 2:
        return "", ""
    return parts[0][:1], parts[-1]


def short_name(name: str) -> str:
    _initial, last = name_parts(name)
    return last.replace("-", " ").title().replace(" ", "-") if last else name


def load_teams() -> dict[str, Team]:
    offense = {row["School-additional"]: row for row in read_csv(RAW / "team-offense.csv")}
    defense = {row["School-additional"]: row for row in read_csv(RAW / "team-defense.csv")}
    ratings = {row["School-additional"]: row for row in read_csv(RAW / "ratings.csv")}
    special = {row["School-additional"]: row for row in read_csv(RAW / "special-teams.csv")}
    standings = {row["School-additional"]: row for row in read_csv(RAW / "standings.csv")}
    teams = {}
    for sid, stand in standings.items():
        off = offense.get(sid)
        deff = defense.get(sid)
        rate = ratings.get(sid)
        kicking = special.get(sid)
        if not off or not deff or not rate or not kicking:
            continue
        teams[sid] = Team(
            school=stand["School"],
            sid=sid,
            games=num(off, "G"),
            points=num(off, "Pts"),
            plays=num(off, "Plays"),
            ypp=num(off, "Total Offense Avg"),
            ypp_allowed=num(deff, "Total Offense Avg"),
            allowed=num(deff, "Pts"),
            giveaways=num(off, "Turnovers Tot"),
            takeaways=num(deff, "Turnovers Tot"),
            special=num(kicking, "Pts") + 6.0 * (num(kicking, "Kick Ret TD") + num(kicking, "Punt Ret TD")),
            osrs=num(rate, "OSRS"),
            dsrs=num(rate, "DSRS"),
            srs=num(rate, "SRS"),
            wins=int(num(stand, "Overall W")),
            losses=int(num(stand, "Overall L")),
            conference=stand.get("Conf") or "",
        )
    if not teams:
        raise SystemExit("Team ratings, offense, defense, and special teams are required.")
    return teams


def load_players() -> dict[str, list[Player]]:
    players: dict[tuple[str, str], Player] = {}

    def record(pid: str, name: str, team: str) -> Player | None:
        if not pid or not team or name == "League Average":
            return None
        key = (team, pid)
        if key not in players:
            players[key] = Player(pid=pid, name=name, team=team)
        return players[key]

    for row in read_csv(RAW / "passing.csv"):
        player = record(row["Player-additional"], row["Player"], row["Team-additional"])
        if player:
            player.games = max(player.games, num(row, "G"))
            player.pass_att = num(row, "Att")
            player.pass_yds = num(row, "Yds")
            player.pass_td = num(row, "TD")
    for row in read_csv(RAW / "rushing.csv"):
        player = record(row["Player-additional"], row["Player"], row["Team-additional"])
        if player:
            player.games = max(player.games, num(row, "G"))
            player.rush_yds = num(row, "Rushing Yds")
    for row in read_csv(RAW / "receiving.csv"):
        player = record(row["Player-additional"], row["Player"], row["Team-additional"])
        if player:
            player.games = max(player.games, num(row, "G"))
            player.rec_yds = num(row, "Receiving Yds")
    for row in read_csv(RAW / "scoring.csv"):
        player = record(row["Player-additional"], row["Player"], row["Team-additional"])
        if player:
            player.games = max(player.games, num(row, "G"))
            player.points = num(row, "Pts")

    by_team: dict[str, list[Player]] = defaultdict(list)
    for player in players.values():
        by_team[player.team].append(player)
    return by_team


def availability(row: dict) -> float:
    """Share of this player's production that is still missing on game day."""
    status = row["Status"]
    comment = row["Comment"]
    if status == "IR" or (status == "Out" and SEASON_RE.search(comment)):
        return 1.0
    if status == "Out" and ONGOING_RE.search(comment):
        return 0.5
    return 0.0


def find_player(roster: list[Player], injury_name: str, position: str) -> Player | None:
    initial, last = name_parts(injury_name)
    if not initial or not last:
        return None
    matches = [player for player in roster if name_parts(player.name) == (initial, last)]
    if position == "QB":
        throwers = [player for player in matches if player.pass_att >= 15]
        if throwers:
            matches = throwers
    if not matches:
        return None
    return max(matches, key=lambda player: player.value)


def quarterbacks(roster: list[Player]) -> list[Player]:
    throwers = [player for player in roster if player.pass_att >= 15]
    return sorted(throwers, key=lambda player: player.pass_att, reverse=True)


def skill_points(player: Player, team: Team, weight: float) -> float:
    if team.games <= 0:
        return 0.0
    baked_points = player.points / team.games
    baked_yards = (player.rush_yds + player.rec_yds) / team.games
    raw = SKILL_KEPT * (baked_points + baked_yards * 0.02)
    return min(SKILL_CAP, raw * weight)


def quarterback_points(starter: Player, backup: Player | None, team: Team, weight: float) -> float:
    if team.games <= 0 or starter.pass_att <= 0:
        return 0.0
    starter_ypg = starter.pass_yds / team.games
    starter_td = starter.pass_td / team.games
    if backup and backup.pass_att >= 30:
        replacement_yards = (backup.pass_yds / backup.pass_att) * (starter.pass_att / team.games) * 0.85
        backup_games = backup.games or team.games
        replacement_td = (backup.pass_td / backup_games) * 0.85
    else:
        replacement_yards = starter_ypg * 0.62
        replacement_td = starter_td * 0.62
    lost = max(0.0, starter_ypg - replacement_yards) * 0.045
    lost += max(0.0, starter_td - replacement_td) * 3.5
    return min(QB_CAP, lost * weight)


def load_injuries(teams: dict[str, Team], rosters: dict[str, list[Player]]) -> dict[str, TeamInjuries]:
    grouped: dict[str, TeamInjuries] = {sid: TeamInjuries() for sid in teams}
    for row in read_csv(RAW / "injuries.csv"):
        sid = row["School-additional"]
        team = teams.get(sid)
        if team is None:
            continue
        weight = availability(row)
        if weight <= 0:
            continue
        position = row["POS"].upper()
        roster = rosters.get(sid, [])
        player = find_player(roster, row["Player"], position)
        offense = 0.0
        defense = 0.0
        if position == "QB":
            starters = quarterbacks(roster)
            if starters and player is not None and player.pid == starters[0].pid:
                backup = starters[1] if len(starters) > 1 else None
                offense = quarterback_points(starters[0], backup, team, weight)
        elif position in SKILL_POSITIONS or position == "K":
            if player is not None:
                offense = skill_points(player, team, weight)
            elif position == "K":
                offense = 1.2 * weight
        elif position in OL_POSITIONS:
            offense = min(2.0, 0.55 * weight)
        elif position in DEFENSE_POINTS:
            defense = DEFENSE_POINTS[position] * weight
        if offense <= 0 and defense <= 0:
            continue
        bucket = grouped[sid]
        bucket.offense += offense
        bucket.defense += defense
        bucket.items.append(
            InjuryItem(name=short_name(row["Player"]), position=position, offense=offense, defense=defense)
        )
    for bucket in grouped.values():
        bucket.offense = min(OFFENSE_CAP, bucket.offense)
        bucket.defense = min(DEFENSE_CAP, bucket.defense)
    return grouped


def load_games(teams: dict[str, Team]) -> list[Game]:
    games = []
    for row in read_csv(RAW / "schedule.csv"):
        winner_id = row["Winner-additional"]
        loser_id = row["Loser-additional"]
        if winner_id not in teams or loser_id not in teams:
            continue
        location = row["game_location"].strip()
        # A blank location means the Winner column is the home team.
        # "@" means that team is the visitor. Neutral games keep schedule order.
        if location == "":
            visitor_id, home_id = loser_id, winner_id
            visitor_score, home_score = row["Loser Pts"], row["Winner Pts"]
        else:
            visitor_id, home_id = winner_id, loser_id
            visitor_score, home_score = row["Winner Pts"], row["Loser Pts"]
        try:
            when = datetime.strptime(row["Date"], "%b %d, %Y").date()
            clock = datetime.strptime(row["Time"].strip(), "%I:%M %p")
        except ValueError:
            continue
        def points(value: str) -> int | None:
            value = value.strip()
            if not value:
                return None
            try:
                return int(value)
            except ValueError:
                return None

        games.append(
            Game(
                when=when,
                time=row["Time"].strip(),
                time_sort=clock,
                visitor=visitor_id,
                home=home_id,
                neutral=location == "N",
                visitor_points=points(visitor_score),
                home_points=points(home_score),
            )
        )
    return games


def league_baseline(teams: dict[str, Team]) -> float:
    """Points per game that makes an average offense against an average defense."""
    clubs = list(teams.values())
    return mean(club.points for club in clubs) - (mean(club.osrs for club in clubs) - mean(club.dsrs for club in clubs))


def expected_points(
    team: Team,
    opponent: Team,
    baseline: float,
    league_takeaways: float,
    league_special: float,
    injury_penalty: float,
    opponent_defense_missing: float,
) -> PointBuild:
    rating = baseline + team.osrs - opponent.dsrs
    points = rating
    ypp_delta = 0.0
    if team.ypp > 0 and opponent.ypp_allowed > 0:
        expected_ypp = 0.5 * team.ypp + 0.5 * opponent.ypp_allowed
        ratio = min(1.25, max(0.75, expected_ypp / team.ypp))
        ypp_delta = points * YPP_WEIGHT * (ratio - 1.0)
        points += ypp_delta
    pace_delta = 0.0
    if team.plays > 0 and opponent.plays > 0:
        pace = (0.5 * (team.plays + opponent.plays)) / team.plays
        pace_delta = points * PACE_WEIGHT * (pace - 1.0)
        points += pace_delta
    expected_giveaways = 0.5 * team.giveaways + 0.5 * opponent.takeaways
    usual_giveaways = 0.5 * team.giveaways + 0.5 * league_takeaways
    turnover_delta = -TURNOVER_WEIGHT * TURNOVER_POINTS * (expected_giveaways - usual_giveaways)
    points += turnover_delta
    special_delta = SPECIAL_TEAMS_WEIGHT * ((team.special - league_special) - (opponent.special - league_special))
    points += special_delta
    points = points - injury_penalty + opponent_defense_missing
    clamped = min(55.0, max(7.0, points))
    return PointBuild(
        rating=rating,
        ypp=ypp_delta,
        pace=pace_delta,
        turnovers=turnover_delta,
        special=special_delta,
        injuries=-injury_penalty,
        opponent_defense=opponent_defense_missing,
        home_field=0.0,
        points=clamped,
    )


def apply_home_field(visitor: PointBuild, home: PointBuild, neutral: bool, home_field: float) -> None:
    if neutral or home_field == 0:
        return
    visitor.home_field = -home_field / 2.0
    home.home_field = home_field / 2.0
    visitor.points += visitor.home_field
    home.points += home.home_field


def estimate_home_field(games: list[Game], teams: dict[str, Team]) -> float:
    residuals = []
    for game in games:
        if not game.played or game.neutral:
            continue
        home = teams[game.home]
        visitor = teams[game.visitor]
        actual = game.home_points - game.visitor_points
        residuals.append(actual - (home.srs - visitor.srs))
    if len(residuals) < 20:
        return 2.5
    return mean(residuals)


def american_odds(probability: float) -> str:
    probability = min(0.97, max(0.03, probability))
    if probability >= 0.5:
        odds = -100.0 * probability / (1.0 - probability)
    else:
        odds = 100.0 * (1.0 - probability) / probability
    rounded = int(round(odds))
    if 0 < rounded < 100:
        rounded = 100
    if -100 < rounded < 0:
        rounded = -100
    return f"{rounded:+d}"


def half_point(value: float) -> float:
    return round(value * 2.0) / 2.0


def spread_label(visitor: str, home: str, visitor_points: float, home_points: float) -> str:
    margin = half_point(home_points - visitor_points)
    if abs(margin) < 0.5:
        return "Pick"
    if margin > 0:
        return f"{home} -{margin:.1f}"
    return f"{visitor} -{abs(margin):.1f}"


def norm_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def project_game(
    game: Game,
    teams: dict[str, Team],
    injuries: dict[str, TeamInjuries],
    baseline: float,
    league_takeaways: float,
    league_special: float,
    home_field: float,
) -> tuple[PointBuild, PointBuild]:
    visitor = teams[game.visitor]
    home = teams[game.home]
    visitor_build = expected_points(
        visitor,
        home,
        baseline,
        league_takeaways,
        league_special,
        injuries[game.visitor].offense,
        injuries[game.home].defense,
    )
    home_build = expected_points(
        home,
        visitor,
        baseline,
        league_takeaways,
        league_special,
        injuries[game.home].offense,
        injuries[game.visitor].defense,
    )
    apply_home_field(visitor_build, home_build, game.neutral, home_field)
    return visitor_build, home_build


def margin_sigma(
    games: list[Game],
    teams: dict[str, Team],
    injuries: dict[str, TeamInjuries],
    baseline: float,
    league_takeaways: float,
    league_special: float,
    home_field: float,
) -> tuple[float, float, float]:
    srs_errors = []
    model_errors = []
    for game in games:
        if not game.played:
            continue
        actual = game.home_points - game.visitor_points
        srs_margin = teams[game.home].srs - teams[game.visitor].srs
        if not game.neutral:
            srs_margin += home_field
        srs_errors.append(actual - srs_margin)
        visitor_build, home_build = project_game(
            game, teams, injuries, baseline, league_takeaways, league_special, home_field
        )
        model_errors.append(actual - (home_build.points - visitor_build.points))
    if len(model_errors) < 20:
        return 14.5, 0.0, 0.0
    srs_mae = mean(abs(error) for error in srs_errors)
    model_mae = mean(abs(error) for error in model_errors)
    sigma = max(MIN_SIGMA, pstdev(model_errors))
    return sigma, srs_mae, model_mae


def injury_note(sid: str, teams: dict[str, Team], injuries: dict[str, TeamInjuries]) -> str:
    bucket = injuries[sid]
    names = [item.name for item in bucket.items if item.offense >= 0.3 or item.defense >= 0.3]
    if not names:
        return ""
    return f"{teams[sid].school} missing {', '.join(names[:4])}"


def projection_row(
    game: Game,
    teams: dict[str, Team],
    injuries: dict[str, TeamInjuries],
    visitor_points: float,
    home_points: float,
    sigma: float,
) -> dict:
    visitor = teams[game.visitor]
    home = teams[game.home]
    margin = home_points - visitor_points
    home_win = norm_cdf(margin / sigma)
    notes = "; ".join(
        note
        for note in (
            injury_note(game.visitor, teams, injuries),
            injury_note(game.home, teams, injuries),
        )
        if note
    )
    return {
        "Date": game.when.isoformat(),
        "Time": game.time,
        "Visitor": visitor.school,
        "Home": home.school,
        "Neutral": "Y" if game.neutral else "",
        "Visitor Points": f"{visitor_points:.1f}",
        "Home Points": f"{home_points:.1f}",
        "Spread": spread_label(visitor.school, home.school, visitor_points, home_points),
        "Total": f"{half_point(visitor_points + home_points):.1f}",
        "Visitor ML": american_odds(1.0 - home_win),
        "Home ML": american_odds(home_win),
        "Notes": notes,
    }


def write_rows(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def print_board(slate: date, rows: list[dict], home_field: float, sigma: float, srs_mae: float, model_mae: float) -> None:
    print(f"{slate:%A, %B %d, %Y}")
    print(
        f"Home field {home_field:.1f} points. "
        f"Backtest MAE {model_mae:.1f} points (SRS alone {srs_mae:.1f}). "
        f"Margin SD {sigma:.1f}."
    )
    print()
    for row in rows:
        place = "vs" if row["Neutral"] else "at"
        neutral = " (Neutral)" if row["Neutral"] else ""
        print(f"{row['Time']:>8}  {row['Visitor']} {place} {row['Home']}{neutral}")
        print(f"         {row['Visitor']} {row['Visitor Points']}  |  {row['Home']} {row['Home Points']}")
        print(f"         {row['Spread']}    O/U {row['Total']}")
        print(f"         {row['Visitor']} {row['Visitor ML']}    {row['Home']} {row['Home ML']}")
        if row["Notes"]:
            print(f"         {row['Notes']}")
        print()


def game_slug(visitor_id: str, home_id: str) -> str:
    return f"{visitor_id}-at-{home_id}"


def round_num(value: float, places: int = 2) -> float:
    return round(value, places)


def side_payload(team: Team, build: PointBuild, bucket: TeamInjuries, moneyline: str) -> dict:
    return {
        "id": team.sid,
        "school": team.school,
        "conference": team.conference,
        "wins": team.wins,
        "losses": team.losses,
        "srs": round_num(team.srs),
        "osrs": round_num(team.osrs),
        "dsrs": round_num(team.dsrs),
        "pointsFor": round_num(team.points, 1),
        "pointsAllowed": round_num(team.allowed, 1),
        "ypp": round_num(team.ypp),
        "yppAllowed": round_num(team.ypp_allowed),
        "plays": round_num(team.plays, 1),
        "giveaways": round_num(team.giveaways),
        "takeaways": round_num(team.takeaways),
        "special": round_num(team.special, 1),
        "projected": round_num(build.points, 1),
        "moneyline": moneyline,
        "build": {
            "rating": round_num(build.rating, 1),
            "ypp": round_num(build.ypp, 1),
            "pace": round_num(build.pace, 1),
            "turnovers": round_num(build.turnovers, 1),
            "special": round_num(build.special, 1),
            "injuries": round_num(build.injuries, 1),
            "opponentDefense": round_num(build.opponent_defense, 1),
            "homeField": round_num(build.home_field, 1),
        },
        "absences": [
            {
                "name": item.name,
                "position": item.position,
                "offense": round_num(item.offense, 1),
                "defense": round_num(item.defense, 1),
            }
            for item in bucket.items
            if item.offense >= 0.05 or item.defense >= 0.05
        ],
    }


def write_slate(
    slate: date,
    games: list[Game],
    teams: dict[str, Team],
    injuries: dict[str, TeamInjuries],
    baseline: float,
    league_takeaways: float,
    league_special: float,
    home_field: float,
    sigma: float,
    model_mae: float,
) -> Path:
    payload_games = []
    for game in games:
        visitor_build, home_build = project_game(
            game, teams, injuries, baseline, league_takeaways, league_special, home_field
        )
        row = projection_row(game, teams, injuries, visitor_build.points, home_build.points, sigma)
        payload_games.append(
            {
                "slug": game_slug(game.visitor, game.home),
                "time": game.time,
                "neutral": game.neutral,
                "spread": row["Spread"],
                "total": float(row["Total"]),
                "notes": row["Notes"],
                "visitor": side_payload(teams[game.visitor], visitor_build, injuries[game.visitor], row["Visitor ML"]),
                "home": side_payload(teams[game.home], home_build, injuries[game.home], row["Home ML"]),
            }
        )
    payload = {
        "date": slate.isoformat(),
        "homeField": round_num(home_field, 1),
        "sigma": round_num(sigma, 1),
        "mae": round_num(model_mae, 1),
        "games": payload_games,
    }
    path = REPO_ROOT / "data" / "processed" / "slates" / f"{slate.isoformat()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def git_executable() -> str:
    found = shutil.which("git")
    if found and found.lower().endswith(".exe"):
        return found
    candidates: list[Path] = []
    if found:
        candidates.append(Path(found).with_suffix(".exe"))
    roots = [
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("LocalAppData", ""),
    ]
    for root in roots:
        if not root:
            continue
        base = Path(root) / "Git"
        candidates.extend(
            [
                base / "cmd" / "git.exe",
                base / "bin" / "git.exe",
                base / "mingw64" / "bin" / "git.exe",
                Path(root) / "Programs" / "Git" / "cmd" / "git.exe",
            ]
        )
    for path in candidates:
        if path.is_file():
            return str(path)
    raise SystemExit("git was not found. Install Git for Windows or add it to PATH.")


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [git_executable(), *args],
        cwd=REPO_ROOT,
        check=check,
        text=True,
        capture_output=True,
    )


def commit_identity() -> list[str]:
    name = git("config", "--get", "user.name", check=False).stdout.strip()
    email = git("config", "--get", "user.email", check=False).stdout.strip()
    if "@" not in email or email.endswith(".local") or "." not in email.rsplit("@", 1)[-1]:
        name = name or "Jack Carbone"
        email = "JackGerow@users.noreply.github.com"
    return ["-c", f"user.name={name}", "-c", f"user.email={email}"]


def publish_data(slate: date) -> None:
    """Commit the raw tables and projections, then push them to origin."""
    paths = ["data/raw", "data/processed"]
    added = git("add", "--", *paths, check=False)
    if added.returncode != 0:
        print(added.stderr.strip() or "Could not stage the projections.", flush=True)
        return
    staged = git("diff", "--cached", "--quiet", "--", *paths, check=False)
    if staged.returncode == 0:
        print("Projections already match the repo. Nothing to push.", flush=True)
        return
    message = f"Publish {slate.isoformat()} college football projections"
    committed = git(*commit_identity(), "commit", "-m", message, "--", *paths, check=False)
    if committed.returncode != 0:
        print((committed.stderr or committed.stdout).strip() or "Could not commit the projections.", flush=True)
        return
    print(f"Committed: {message}", flush=True)
    pushed = git("push", "-u", "origin", "HEAD", check=False)
    if pushed.returncode != 0:
        print((pushed.stderr or pushed.stdout).strip() or "Could not push the projections.", flush=True)
        return
    print("Pushed data/raw and data/processed to origin.", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, default=date.today(), help="Slate date, YYYY-MM-DD")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--no-push", action="store_true", help="Write the files without committing or pushing")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    teams = load_teams()
    rosters = load_players()
    injuries = load_injuries(teams, rosters)
    games = load_games(teams)
    baseline = league_baseline(teams)
    clubs = list(teams.values())
    league_takeaways = mean(club.takeaways for club in clubs)
    league_special = mean(club.special for club in clubs)
    home_field = estimate_home_field(games, teams)
    sigma, srs_mae, model_mae = margin_sigma(
        games, teams, injuries, baseline, league_takeaways, league_special, home_field
    )
    slate = [game for game in games if game.when == args.date]
    slate.sort(key=lambda game: game.time_sort)
    if not slate:
        raise SystemExit(f"No games on {args.date.isoformat()} in data/raw/schedule.csv.")
    rows = []
    for game in slate:
        visitor_build, home_build = project_game(
            game, teams, injuries, baseline, league_takeaways, league_special, home_field
        )
        rows.append(projection_row(game, teams, injuries, visitor_build.points, home_build.points, sigma))
    write_rows(args.output, rows)
    slate_path = write_slate(
        args.date, slate, teams, injuries, baseline, league_takeaways, league_special, home_field, sigma, model_mae
    )
    print_board(args.date, rows, home_field, sigma, srs_mae, model_mae)
    print(f"Wrote {len(rows)} games to {args.output.relative_to(REPO_ROOT)}")
    print(f"Wrote {slate_path.relative_to(REPO_ROOT)}")
    if args.no_push:
        print("Skipping git push (--no-push).")
        return
    publish_data(args.date)


if __name__ == "__main__":
    main()
