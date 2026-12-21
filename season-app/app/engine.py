"""Bridge to the rules engine in `shadow/`.

The engine is the source of truth for every number this app shows. Nothing
here computes points, decides a formation or resolves a fixture — it loads
data, calls the engine, and hands back plain dictionaries for the templates.

That boundary is the whole architecture. If a scoring rule needs to change it
changes in `shadow/`, and this file doesn't move.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

SHADOW = Path(os.environ.get("SHADOW_DIR")
              or Path(__file__).resolve().parents[2] / "shadow")
DATA = SHADOW / "data"

# The shadow modules import each other by bare module name, so the directory
# itself has to be importable rather than the package above it.
if str(SHADOW) not in sys.path:
    sys.path.insert(0, str(SHADOW))

from h2h import WIN, DRAW, gameweek_scores          # noqa: E402
from score_league import best_xi, load_positions    # noqa: E402
from lineups import (                               # noqa: E402
    XI_SIZE, apply_autosubs, effective_lineup, form_before, legal_formation,
    lineup_source_gameweek,
    load_lineups, minutes_from_gameweek, reconcile, round_is_over,
    suggest_lineup, validate as validate_lineup,
)
from mechanics import (                             # noqa: E402
    BOOST_RESULT, BOOST_USES_PER_SEASON, apply_transactions, boost_pct,
    boost_value, frozen_after, league_table, process_waivers, setting,
    snake_order, validate_trade,
)
from scoring import (contributions, entry_breakdown,  # noqa: E402
                     provisional_bonus, score_entry)


# Data written by the running app rather than baked into the image. The
# container's copy of shadow/data is replaced on every deploy, so anything
# imported through the admin has to live on the mounted volume or it lasts
# until the next push and then silently reverts to whatever was committed.
#
# Only the draft roster goes here, and only because it is set once and then
# never edited: trades and waivers are transactions applied on top of it, not
# changes to it. A file the fetcher rewrites daily would be a bad fit.
LIVE = Path(os.environ.get("LIVE_DATA_DIR")
            or (Path("/data") if Path("/data").is_dir() else DATA / "live"))


def _source(name):
    """Where a data file actually is: the volume's copy wins over the image."""
    imported = LIVE / name
    return imported if imported.exists() else DATA / name


def _read(name):
    path = _source(name)
    if not path.exists():
        return None
    return json.loads(path.read_text())


def gameweek_files():
    return sorted(DATA.glob("gw*.json"))


# Everything a refresh can rewrite. This list is the cache's whole notion of
# "the data changed", so a file the fetcher writes and this misses is a file
# whose new contents never reach a page: the refresh runs, the disk updates,
# and the app carries on serving what it had until the process restarts.
#
# players.json is the one that bites. Between rounds it is the ONLY thing that
# changes — injury news, suspensions, a player transferred to another club —
# which is precisely what the daily refresh exists to pick up.
WATCHED = ("squads.json", "fixtures.json", "players.json", "pl_fixtures.json")


def data_version():
    """A cheap fingerprint of the data on disk, for cache invalidation.

    Scoring a season is fast, but it isn't free, and the data only changes
    when the fetcher writes. Keying the cache on file mtimes means a refresh
    is picked up immediately without a restart.
    """
    # Through _source, so an imported squad file invalidates the cache the
    # moment it lands. Fingerprinting the image's copy instead would mean a
    # draft imported through the admin did not reach a page until the process
    # restarted — which is exactly how players.json bit once already.
    files = gameweek_files() + [_source(name) for name in WATCHED]
    return tuple((f.name, f.stat().st_mtime_ns) for f in files if f.exists())


def team_names(squad_teams, renamed=None):
    """What each team is called: the draft file, then whatever they renamed
    themselves to.

    The squad file is the roster of record and carries the name from draft
    day. A manager can change theirs afterwards, and that has to show up
    everywhere the name does — the table, the fixtures, the stats — rather
    than only in the places that read the database.
    """
    names = {t["key"]: t.get("team", t["key"]) for t in squad_teams}
    names.update({k: v for k, v in (renamed or {}).items() if v})
    return names


def state(gw: dict) -> str:
    """How settled a gameweek's numbers are — never dress one up as final."""
    if gw.get("data_checked"):
        return "final"
    if gw.get("finished"):
        return "provisional"
    return "in progress"


def concluded(gw_state: str) -> bool:
    """Whether a round's games are over, whatever is left to double-check.

    "provisional" counts: every match has been played and the score is the
    score, bar a late bonus adjustment. Waiting for "final" would leave any
    retrospective read of the season several days behind the football.
    """
    return gw_state in ("final", "provisional")


def merge_lineups(stored):
    """Real submissions laid over the committed placeholder file.

    Replacing the file outright would let a team picked for one gameweek
    silently rewrite an earlier, already-played round: the placeholder would
    vanish from gameweek 1 and its scores would change under everyone. Merging
    per manager per gameweek means a submission only ever affects its own
    round, and the placeholder retires quietly as real teams replace it.
    """
    merged = {}
    for gw, teams in (load_lineups() or {}).items():
        merged[int(gw)] = dict(teams)
    for gw, teams in (stored or {}).items():
        merged.setdefault(int(gw), {}).update(teams)
    return merged


@lru_cache(maxsize=8)
def _season(version, lineup_key, lineups_json, real_keys,
            transactions_json, managers_json, names_json=None):
    """Score the whole season. Cached on the data fingerprint, not on time.

    `lineups_json` is passed in rather than read here so the app can serve
    submissions from the database while the shadow scripts keep using the
    file. Both arrive in the same shape, so the engine can't tell them apart.
    """
    lineups_in = json.loads(lineups_json) if lineups_json else None
    real = set(real_keys or ())
    transactions = json.loads(transactions_json) if transactions_json else []
    drafted = json.loads(managers_json) if managers_json else {}
    pl_fixtures = _read("pl_fixtures.json") or []
    squads = _read("squads.json")
    fixtures = _read("fixtures.json")
    if not squads or not fixtures:
        return {"ready": False, "reason": "no squads or fixture list yet"}

    positions = load_positions()
    from_file = lineups_in is None
    lineups = ({int(k): v for k, v in lineups_in.items()} if not from_file
               else load_lineups() or {})
    # The committed lineups file is a worked example — teams filled in from
    # draft price so the engine had something to score. Nobody picked those
    # elevens, and the page must not imply anyone did.
    placeholder_file = _lineups_are_seeded()
    names = team_names(squads["teams"], json.loads(names_json or "{}"))

    by_gw = {}
    for fx in fixtures["fixtures"]:
        by_gw.setdefault(fx["gameweek"], []).append(fx)

    table = {t["key"]: dict(key=t["key"], team=names[t["key"]], P=0, W=0, D=0,
                            L=0, PF=0, PA=0, Pts=0)
             for t in squads["teams"]}
    rounds = []

    managers_arg = {k: {"name": v.get("name"), "club": v.get("club"),
                        "sacked_from": v.get("sacked_from")}
                    for k, v in drafted.items()}
    # Standings drive waiver priority, and the standings going into a gameweek
    # are the table after the one before — so this is resolved as the season is
    # scored, not once up front. Everything is recomputed each round because a
    # waiver in round three changes who owns whom in round four.
    standings = {}
    boosts_allowed = set()
    squads_at = {}
    adjustments = {}
    # Goals, assists and the rest, credited to the manager who had the player
    # in their eleven that week — not to whoever happens to own him now.
    RETURNS = ("goals", "assists", "clean_sheets", "defcon", "bonus")
    returns = {t["key"]: {m: 0 for m in RETURNS} for t in squads["teams"]}
    by_player = {t["key"]: {} for t in squads["teams"]}

    for path in gameweek_files():
        gw = json.loads(path.read_text())
        n = gw["gameweek"]

        if transactions:
            ranked_now = sorted(
                table.values(),
                key=lambda r: (-r["Pts"], -(r["PF"] - r["PA"]), -r["PF"]))
            standings[n] = [r["key"] for r in ranked_now]
            moved, adjustments, boost_log, _, _, _ = apply_transactions(
                squads, transactions, n, managers=managers_arg,
                standings=standings, opponents=opponents())
            boosts_allowed = {(b["gameweek"], b["team"]) for b in boost_log}
            squads_at = moved

        _, hindsight = gameweek_scores(path, squads, positions)

        # Where a manager submitted an XI, that's their score. Where nobody
        # has, the best available XI stands in — and the page says which.
        pts = {}
        elements = {}
        for el in gw["elements"]:
            pos = positions.get(el["id"])
            if pos is not None:
                pts[el["id"]] = score_entry(el, pos)
                elements[el["id"]] = el
        minutes = minutes_from_gameweek(gw)
        # Two rules that both hang on the round being over. Goals and the rest
        # are only banked once it is, because half a gameweek's returns are a
        # different week rather than a smaller one. And autosubs are an
        # end-of-round settlement: mid-round, a starter who hasn't kicked off
        # yet is indistinguishable from one who didn't play, and substituting
        # him out hands his shirt to whoever happened to play first.
        settled = round_is_over(gw)
        count_returns = settled

        scores, sources, boosts, moves = {}, {}, {}, {}
        for team in squads["teams"]:
            key = team["key"]
            roster = squads_at.get(key, team["squad"])
            picked, bench, how = effective_lineup(key, n, lineups, roster)
            if picked:
                # Was this eleven chosen by a person? Ask of the round it was
                # actually picked in, not of this one. A pick rolls over until
                # it is changed, so a manager who set a team in gameweek one
                # and left it alone has a real team in every round after —
                # checking only this round called all of those a placeholder,
                # which told them their score came from a made-up eleven.
                from_gw = lineup_source_gameweek(key, n, lineups)
                if from_gw is None or (from_gw, key) not in real:
                    how = "placeholder"
                final_xi, _ = apply_autosubs(picked, bench, minutes, settled)
                scores[key] = sum(pts.get(p["id"], 0) for p in final_xi)
                sources[key] = how
                for player in final_xi if count_returns else ():
                    el = elements.get(player["id"])
                    pos = positions.get(player["id"])
                    if el is None or pos is None:
                        continue
                    got = contributions(el, pos)
                    for metric, count in got.items():
                        if not count:
                            continue
                        returns[key][metric] += count
                        seen = by_player[key].setdefault(
                            player["id"],
                            {"name": player["name"],
                             **{m: 0 for m in RETURNS}})
                        seen[metric] += count
            else:
                scores[key] = hindsight.get(key, 0)
                sources[key] = "best available"

            # A boost multiplies the XI that actually played, so it is priced
            # after the eleven is settled and the substitutions resolved.
            if (n, key) in boosts_allowed:
                club = (drafted.get(key) or {}).get("club")
                if club is not None:
                    gained, detail = boost_value(scores[key], club, n, pl_fixtures)
                    scores[key] += gained
                    boosts[key] = {"points": gained, "club": clubs().get(club, {}).get("name"),
                                   **detail}

            # Points that changed hands: paid for a trade, or drawn from the
            # bank. The team page has always counted these; the table has to
            # count them too, or a manager tops it on a score they spent.
            move = adjustments.get(n, {}).get(key, 0)
            if move:
                scores[key] += move
                moves[key] = move

        matches = []
        for fx in by_gw.get(n, []):
            h, a = fx["home"], fx["away"]
            hs, as_ = scores.get(h, 0), scores.get(a, 0)
            for t, sf, sa in ((h, hs, as_), (a, as_, hs)):
                row = table[t]
                row["P"] += 1
                row["PF"] += sf
                row["PA"] += sa
                if sf > sa:
                    row["W"] += 1
                    row["Pts"] += WIN
                elif sf == sa:
                    row["D"] += 1
                    row["Pts"] += DRAW
                else:
                    row["L"] += 1
            matches.append({
                "home_boost": boosts.get(h), "away_boost": boosts.get(a),
                "home_move": moves.get(h, 0), "away_move": moves.get(a, 0),
                "home": names[h], "away": names[a],
                "home_key": h, "away_key": a,
                "home_score": hs, "away_score": as_,
                "home_source": sources.get(h), "away_source": sources.get(a),
            })

        rounds.append({
            "gameweek": n,
            "name": gw.get("name") or f"Gameweek {n}",
            "state": state(gw),
            "deadline": gw.get("deadline_time"),
            "matches": matches,
            "boosts": boosts,
            "high": max(scores.values()) if scores else 0,
            "low": min(scores.values()) if scores else 0,
            "average": round(sum(scores.values()) / len(scores)) if scores else 0,
        })

    ranked = sorted(table.values(),
                    key=lambda r: (-r["Pts"], -(r["PF"] - r["PA"]), -r["PF"]))
    for i, row in enumerate(ranked, 1):
        row["rank"] = i
        row["diff"] = row["PF"] - row["PA"]

    # Scores that came from a team its manager actually chose — including one
    # picked in an earlier round and left alone since. A pick rolls over until
    # it is changed, so counting a rollover as "not submitted" both scolded
    # managers who had nothing to change and, worse, said their score came
    # from the best available XI when it had not.
    STAND_IN = ("best available", "placeholder")
    submitted = sum(1 for r in rounds for m in r["matches"]
                    for src in (m["home_source"], m["away_source"])
                    if src and src not in STAND_IN)
    # The placeholder label belongs on the page for as long as the rounds on
    # show are still standing on it — a team saved for a future gameweek
    # doesn't change what gameweek 1 was scored from.
    seeded = placeholder_file and submitted == 0
    total_slots = sum(len(r["matches"]) * 2 for r in rounds)

    return {
        "ready": True,
        "table": ranked,
        "rounds": list(reversed(rounds)),
        "played": len(rounds),
        "scheduled": len(by_gw),
        "submitted_share": (submitted, total_slots),
        "seeded_lineups": seeded,
        "returns": {key: {**totals,
                          "best": {m: max(
                              (pl for pl in by_player[key].values() if pl[m]),
                              key=lambda pl: pl[m], default=None)
                              for m in RETURNS}}
                    for key, totals in returns.items()},
    }


def _lineups_are_seeded():
    """Whether the lineups on disk are the worked example rather than real.

    The file says so itself. Trusting its own note beats guessing from the
    shape of the data, and it stops being true the moment real submissions
    replace it.
    """
    raw = _read("lineups.json")
    if not raw:
        return False
    return "worked example" in (raw.get("note") or "").lower()


def season(stored=None, transactions=None, drafted=None, names=None):
    """Score the season: submitted elevens, plus whatever was declared.

    `stored` is what managers saved as lineups, `transactions` everything else
    they declared, `drafted` which club each team's manager runs, `names` what
    they have renamed their teams to. All four are in the cache key, so a
    boost played or a name changed a moment ago is reflected on the next page
    load without a restart.
    """
    tx = json.dumps(transactions or [], sort_keys=True) if transactions else None
    mg = json.dumps(drafted or {}, sort_keys=True) if drafted else None
    nm = json.dumps(names or {}, sort_keys=True) if names else None
    if not stored:
        return _season(data_version(), 0, None, (), tx, mg, nm)
    merged = merge_lineups(stored)
    real = tuple(sorted((int(gw), key)
                        for gw, teams in stored.items() for key in teams))
    payload = json.dumps({str(k): v for k, v in sorted(merged.items())},
                         sort_keys=True)
    return _season(data_version(), len(payload), payload, real, tx, mg, nm)


# Longer than the gap between two scheduled refreshes would be, so a single
# missed run doesn't cry wolf, but short enough that a day of injury news going
# missing is visible on /health rather than being noticed by a manager.
STALE_AFTER_HOURS = 30


def data_age():
    """When the data on disk was last written, and how long ago that was.

    Watches everything a refresh can rewrite. Without this the only way to
    tell a working refresh from a dead one was to know what the numbers ought
    to say, which is no way to run a deployment.
    """
    files = [DATA / name for name in WATCHED] + gameweek_files()
    stamps = [f.stat().st_mtime for f in files if f.exists()]
    if not stamps:
        return None
    newest = max(stamps)
    hours = (datetime.now(timezone.utc).timestamp() - newest) / 3600
    return {
        "written_at": datetime.fromtimestamp(
            newest, timezone.utc).isoformat(timespec="seconds"),
        "hours_ago": round(hours, 1),
        "stale": hours > STALE_AFTER_HOURS,
    }


def stale():
    """Has nothing been written for longer than a refresh cycle?"""
    age = data_age()
    return bool(age and age["stale"])


def freshness():
    """What data is on disk and how settled it is — the health page's job."""
    files = gameweek_files()
    latest = None
    if files:
        gw = json.loads(files[-1].read_text())
        latest = {
            "gameweek": gw["gameweek"],
            "state": state(gw),
            "fetched_at": gw.get("fetched_at"),
            "players": len(gw.get("elements", [])),
        }
    meta = _read("players.json") or {}
    return {
        "gameweeks_on_disk": len(files),
        "latest": latest,
        "players": len(meta.get("names") or {}),
        # None means the file predates the fetcher learning to ask, which is
        # not the same as nobody being injured.
        "availability": (len(meta["availability"])
                         if "availability" in meta else None),
        "squads": bool((DATA / "squads.json").exists()),
        "fixtures": bool((DATA / "fixtures.json").exists()),
        "written": data_age(),
        "shadow_dir": str(SHADOW),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


# FPL locks a gameweek 90 minutes before its first kick-off. Deriving the
# deadline that way lets the app know about rounds that haven't happened yet,
# where no gameweek file exists — which is exactly the round a manager wants
# to pick a team for.
DEADLINE_BEFORE_KICKOFF = timedelta(minutes=90)


def calendar():
    """Every gameweek of the season, newest first.

    Built from the Premier League fixture list, which covers all 38 rounds
    from day one, and overlaid with real data wherever a round has been
    downloaded. A season app that only knew about finished rounds could never
    show you the team sheet you actually need.
    """
    rounds = {}
    for fx in _read("pl_fixtures.json") or []:
        event, kickoff = fx.get("event"), fx.get("kickoff_time")
        if not event or not kickoff:
            continue
        first = rounds.setdefault(event, {"gameweek": event, "kickoff": kickoff})
        if kickoff < first["kickoff"]:
            first["kickoff"] = kickoff

    for entry in rounds.values():
        entry["name"] = f"Gameweek {entry['gameweek']}"
        entry["deadline"] = (_parse(entry["kickoff"]) - DEADLINE_BEFORE_KICKOFF
                             ).isoformat().replace("+00:00", "Z")
        entry["state"] = "upcoming"

    # A downloaded round knows better than the fixture list: it carries FPL's
    # own deadline and how settled the stats are.
    for path in gameweek_files():
        gw = json.loads(path.read_text())
        entry = rounds.setdefault(gw["gameweek"], {"gameweek": gw["gameweek"]})
        entry.update(name=gw.get("name") or f"Gameweek {gw['gameweek']}",
                     deadline=gw.get("deadline_time") or entry.get("deadline"),
                     state=state(gw), has_data=True)

    return sorted(rounds.values(), key=lambda g: -g["gameweek"])


def gameweeks():
    """Only the rounds we hold data for, newest first."""
    return [g for g in calendar() if g.get("has_data")]


@lru_cache(maxsize=1)
def _opponents(version):
    """Who each team plays, round by round: {gameweek: {team: opponent}}."""
    fixtures = _read("fixtures.json") or {}
    out = {}
    for fx in fixtures.get("fixtures", []):
        gw = out.setdefault(fx["gameweek"], {})
        gw[fx["home"]] = fx["away"]
        gw[fx["away"]] = fx["home"]
    return out


# What FPL's status letters mean, in the order of how worried to be.
_OUT = {"i": "injured", "s": "suspended", "u": "unavailable",
        "n": "not in the squad"}


@lru_cache(maxsize=1)
def _availability(version):
    return (_read("players.json") or {}).get("availability") or {}


def availability(player_id=None):
    """Injuries, suspensions and doubts, as the last fetch found them.

    Returns None for a player with nothing against their name — which is most
    of them, and also everyone at all if the data predates the fetcher
    learning to ask. A missing file means no flags, never false ones.
    """
    data = _availability(data_version())
    if player_id is None:
        return data
    return data.get(str(player_id))


def flag(entry):
    """A doubt turned into something a page can draw.

    Two levels, because a manager only really needs to know "he isn't playing"
    from "he might not". Red is out or no chance at all; amber is a doubt with
    a number attached.
    """
    if not entry:
        return None
    chance = entry.get("chance")
    status = entry.get("status") or "a"
    out = status in _OUT
    level = "red" if chance == 0 or (out and chance is None) else "amber"
    if out and chance in (None, 0):
        why = _OUT[status].capitalize()
    elif chance is not None:
        why = f"{chance}% chance of playing"
    else:
        why = "Doubtful"
    news = entry.get("news") or ""
    # FPL's own note usually already says the chance, so showing both reads as
    # a stutter: "25% chance of playing — Ankle injury - 25% chance of playing".
    return {"level": level, "why": why, "news": news,
            "text": news or why, "chance": chance}


def with_availability(players):
    """The same list back, each player carrying their flag if they have one."""
    marks = availability()
    out = []
    for player in players:
        mark = flag(marks.get(str(player["id"])))
        out.append({**player, "flag": mark} if mark else dict(player))
    return out


def opponents(gameweek=None):
    """The head-to-head draw, for the whole season or one round of it."""
    draw = _opponents(data_version())
    return draw.get(gameweek, {}) if gameweek is not None else draw


# (key, what the dropdown calls it, what a single one of them is)
RETURN_METRICS = [
    ("goals", "Goals", "goal"),
    ("assists", "Assists", "assist"),
    ("clean_sheets", "Clean sheets", "clean sheet"),
    ("defcon", "Defensive contributions", "defensive contribution"),
    ("bonus", "Bonus points", "bonus point"),
]

CLOSE_MARGIN = 3        # a game decided by a substitute's late goal
BLOWOUT_MARGIN = 20     # a game that was never in doubt


def _nothing_yet(names, live=None):
    """The full analytics shape with nothing in it.

    Before the first round finishes there is genuinely nothing to say, and
    the page still has to render — returning a short dict would leave the
    template reaching into keys that aren't there.
    """
    return {
        "played": 0, "through": None, "live": live,
        "weeks": [], "teams": [], "names": names,
        "close": CLOSE_MARGIN, "blowout": BLOWOUT_MARGIN,
        "league_average": 0.0, "max_spread": 0, "max_luck": 0,
        "max_margin": 0, "max_average": 0, "max_difficulty": 0, "par": 0.0,
        "returns": RETURN_METRICS,
        "max_return": {m: 0 for m, _, _ in RETURN_METRICS},
    }


def analytics(season_data):
    """The season read sideways: form, volatility, luck and margins.

    All of it comes off the rounds the engine has already scored, so these
    numbers are the same ones on the table — boosts and traded points
    included. Nothing here needs the FPL API.

    Every section says how many rounds it has to work with. A standard
    deviation over one gameweek is not a fact about a manager, and the page
    has to be able to say so rather than print 0.0 and look authoritative.

    A round still being played is left out entirely. Every figure here is a
    verdict on a completed week — form, consistency, luck, margins — and a
    round two thirds of the way through supplies none of that: a team whose
    players kick off on Monday reads as a 0, which is not a bad week, it is
    a week that hasn't happened. The table goes on updating live; this page
    stops at the last round that finished and says which one that was.
    """
    every = list(reversed(season_data.get("rounds") or []))   # oldest first
    rounds = [r for r in every if concluded(r["state"])]
    unfinished = [r["gameweek"] for r in every if not concluded(r["state"])]
    live = unfinished[-1] if unfinished else None
    table = season_data.get("table") or []
    names = {r["key"]: r["team"] for r in table}
    if not rounds or not table:
        return _nothing_yet(names, live)

    weeks = [r["gameweek"] for r in rounds]
    scores, results, margins, faced = {}, {}, {}, {}
    for key in names:
        scores[key], results[key], margins[key] = [], [], []
        faced[key] = []

    for week, rnd in enumerate(rounds):
        for m in rnd["matches"]:
            h, a = m["home_key"], m["away_key"]
            hs, as_ = m["home_score"], m["away_score"]
            for me, mine, theirs, them in ((h, hs, as_, a), (a, as_, hs, h)):
                if me not in scores:
                    continue
                scores[me].append(mine)
                results[me].append("W" if mine > theirs
                                   else "D" if mine == theirs else "L")
                margins[me].append(mine - theirs)
                # Who it was and what they put up, which is the difference
                # between "a hard week" and "a good team having a bad one".
                # `week` is kept because everything about how hard this looked
                # at the time has to be read as of then, not as of now.
                faced[me].append({"gameweek": rnd["gameweek"], "key": them,
                                  "week": week, "scored": theirs})

    # League position after each round, so form can say which way a team is
    # travelling rather than only where it has arrived.
    ranks = {key: [] for key in names}
    running = {key: dict(Pts=0, PF=0, PA=0) for key in names}
    for rnd in rounds:
        for m in rnd["matches"]:
            h, a = m["home_key"], m["away_key"]
            hs, as_ = m["home_score"], m["away_score"]
            for me, mine, theirs in ((h, hs, as_), (a, as_, hs)):
                if me not in running:
                    continue
                running[me]["PF"] += mine
                running[me]["PA"] += theirs
                running[me]["Pts"] += (WIN if mine > theirs
                                       else DRAW if mine == theirs else 0)
        order = sorted(running, key=lambda k: (-running[k]["Pts"],
                                               -(running[k]["PF"] - running[k]["PA"]),
                                               -running[k]["PF"]))
        for place, key in enumerate(order, 1):
            ranks[key].append(place)

    # Expected wins: the share of the league a team outscored each week. Beat
    # everyone and it's a full win; beat half of them and a draw's worth. The
    # gap to actual wins is the luck — the same score can be a win or a loss
    # depending only on who the fixture list paired you with.
    expected = {key: 0.0 for key in names}
    for i in range(len(rounds)):
        week = {key: scores[key][i] for key in names if i < len(scores[key])}
        for key, mine in week.items():
            others = [v for k, v in week.items() if k != key]
            if not others:
                continue
            beat = sum(1 for v in others if mine > v)
            drew = sum(1 for v in others if mine == v)
            expected[key] += (beat + drew / 2) / len(others)

    got = season_data.get("returns") or {}
    # A season scored before returns were counted, or a team with no eleven
    # yet, still has to render — so every team gets the full shape.
    blank = {m: 0 for m, _, _ in RETURN_METRICS}
    blank["best"] = {m: None for m, _, _ in RETURN_METRICS}
    teams = []
    for row in table:
        key = row["key"]
        mine = scores[key]
        wins = results[key].count("W")
        won = [m for m in margins[key] if m > 0]
        lost = [-m for m in margins[key] if m < 0]
        teams.append({
            # Where the team stood when the last counted round ended, not
            # where a half-played round has it now — otherwise the arrow
            # measures a live position against a settled one.
            "key": key, "team": row["team"], "rank": ranks[key][-1],
            "played": len(mine),
            "scores": mine,
            "results": results[key],
            "form": results[key][-5:],
            "ranks": ranks[key],
            "rank_then": ranks[key][-6] if len(ranks[key]) > 5 else (
                ranks[key][0] if ranks[key] else None),
            "average": _mean(mine),
            "spread": _stdev(mine),
            "low": min(mine) if mine else 0,
            "high": max(mine) if mine else 0,
            "range": (max(mine) - min(mine)) if mine else 0,
            "wins": wins,
            "expected_wins": round(expected[key], 1),
            "luck": round(wins - expected[key], 1),
            "won_by": _mean(won),
            "lost_by": _mean(lost),
            "close_wins": sum(1 for m in won if m <= CLOSE_MARGIN),
            "close_losses": sum(1 for m in lost if m <= CLOSE_MARGIN),
            "blowout_wins": sum(1 for m in won if m >= BLOWOUT_MARGIN),
            "blowout_losses": sum(1 for m in lost if m >= BLOWOUT_MARGIN),
            "returns": {**blank, **got.get(key, {})},
        })

    teams.sort(key=lambda t: t["rank"])

    # ── Who the draw gave you ──────────────────────────────────────────────
    # The same score is a win or a loss depending on the fixture list, which
    # `luck` already measures. This is the half before that: whether the
    # teams themselves were any good.
    #
    # Read as of the week it was played, not as of today. Where a team
    # finished is hindsight: half of them were not that team yet. What a
    # manager actually walked into was the table as it stood that morning.
    #
    # Nobody has a position before a ball is kicked, so week one counts as
    # exactly average — which is true, and better than dropping the week or
    # inventing an order for it.
    by_key = {t["key"]: t for t in teams}
    par = _mean([t["average"] for t in teams])
    finished = {t["key"]: t["rank"] for t in teams}
    middle = (len(teams) + 1) / 2

    def standing_before(key, week):
        """Where a team sat going into a round — the table they faced."""
        return ranks[key][week - 1] if week else None

    for team in teams:
        met = [f for f in faced[team["key"]] if f["key"] in by_key]
        calibre, places = [], []
        for f in met:
            them = f["key"]
            # Their scores in the weeks they were not playing you. Both legs
            # once the draw comes round twice, which is why this is a filter
            # rather than dropping one week.
            apart = [s for i, s in enumerate(by_key[them]["scores"])
                     if faced[them][i]["key"] != team["key"]]
            f["their_average"] = _mean(apart or by_key[them]["scores"])
            f["their_place"] = standing_before(them, f["week"])
            f["their_rank_now"] = finished.get(them)
            # What they had been averaging when you met them, which is the
            # form you were actually up against. Empty in week one, when
            # nobody had a record yet.
            before = by_key[them]["scores"][:f["week"]]
            f["their_form"] = _mean(before) if before else None
            calibre.append(f["their_average"])
            places.append(f["their_place"] if f["their_place"] is not None
                          else middle)
        team["faced"] = met
        team["opponent_calibre"] = _mean(calibre)
        team["opponent_scored"] = _mean([f["scored"] for f in met])
        team["opponent_place"] = _mean(places)
        team["opponent_rank_now"] = _mean([finished[f["key"]] for f in met
                                           if f["key"] in finished])
        team["calibre_vs_par"] = round(team["opponent_calibre"] - par, 1)
        team["faced_vs_par"] = round(team["opponent_scored"] - par, 1)

    # The headline: how far up the table your opponents sat when you played
    # them, against what the league averaged. Positive is a harder draw.
    # Measured against the league's own mean rather than against the middle,
    # so it cancels to nothing across fourteen teams however the draw fell.
    level = _mean([t["opponent_place"] for t in teams]) if teams else middle
    for team in teams:
        team["difficulty"] = round(level - team["opponent_place"], 2)

    # Bars are drawn as a share of the widest, so the scale travels with the
    # data rather than being guessed at in the template.
    return {
        "played": len(rounds),
        # The last round counted, and the one being played that isn't — the
        # page has to be able to name both rather than quietly drop a week.
        "through": weeks[-1],
        "live": live,
        "weeks": weeks,
        "teams": teams,
        "names": names,
        "close": CLOSE_MARGIN,
        "blowout": BLOWOUT_MARGIN,
        "league_average": _mean([t["average"] for t in teams]),
        "max_spread": max([t["spread"] or 0 for t in teams], default=0),
        "max_luck": max([abs(t["luck"]) for t in teams], default=0),
        "max_margin": max([max(t["won_by"], t["lost_by"]) for t in teams],
                          default=0),
        "max_average": max([t["average"] for t in teams], default=0),
        "max_difficulty": max([abs(t["difficulty"]) for t in teams], default=0),
        # The middle of the road, so a bar can be drawn either side of it.
        "par": par,
        "par_place": round(_mean([t["opponent_place"] for t in teams]), 1)
        if teams else 0.0,
        # One scale per metric, so a bar means the same thing down a column.
        "returns": RETURN_METRICS,
        "max_return": {m: max([t["returns"][m] for t in teams], default=0)
                       for m, _, _ in RETURN_METRICS},
    }


def _mean(values):
    return round(sum(values) / len(values), 1) if values else 0.0


def _stdev(values):
    """Population standard deviation, or None when it would be meaningless.

    One score has no spread and two barely do; printing 0.0 for a manager who
    has played once would read as "remarkably consistent".
    """
    if len(values) < 2:
        return None
    avg = sum(values) / len(values)
    return round((sum((v - avg) ** 2 for v in values) / len(values)) ** 0.5, 1)


def fixture_list(scored=None, names=None):
    """Every round of the season, played or not, oldest first.

    The table can only speak for rounds that have been scored. The other
    twenty-odd are already fixed, and who you play in gameweek 30 is a reason
    to make a trade in gameweek 12 — so the whole list goes on the page, with
    scores filled in as far as they go.
    """
    fixtures = _read("fixtures.json")
    squads = _read("squads.json")
    if not fixtures or not squads:
        return []

    names = team_names(squads["teams"], names)
    played = {r["gameweek"]: r for r in (scored or [])}
    meta = {g["gameweek"]: g for g in calendar()}

    by_gw = {}
    for fx in fixtures["fixtures"]:
        by_gw.setdefault(fx["gameweek"], []).append(fx)

    rounds = []
    for n in sorted(by_gw):
        if n in played:
            rounds.append({**played[n], "played": True})
            continue
        info = meta.get(n, {})
        rounds.append({
            "gameweek": n,
            "name": info.get("name") or f"Gameweek {n}",
            "state": info.get("state") or "upcoming",
            "deadline": info.get("deadline"),
            "played": False,
            "matches": [{"home": names.get(fx["home"], fx["home"]),
                         "away": names.get(fx["away"], fx["away"]),
                         "home_key": fx["home"], "away_key": fx["away"]}
                        for fx in by_gw[n]],
        })
    return rounds


def current_gameweek():
    """The round managers should be picking a team for.

    The next one still open, or failing that the most recent — a manager
    arriving mid-week wants this week's team sheet, not last week's result.
    """
    rounds = calendar()
    if not rounds:
        return None
    now = datetime.now(timezone.utc)
    upcoming = [g for g in rounds
                if g.get("deadline") and _parse(g["deadline"]) > now]
    return min(upcoming, key=lambda g: g["gameweek"]) if upcoming else rounds[0]


def live_gameweek():
    """The round whose matches are actually being played.

    Not the same question as `current_gameweek`, which answers "what am I
    picking for" and moves on the moment a deadline passes. On a Saturday
    afternoon the round being picked for is next week's; the round on the
    television is the one whose deadline went by most recently.
    """
    rounds = [g for g in calendar() if g.get("deadline")]
    if not rounds:
        return None
    now = datetime.now(timezone.utc)
    gone = [g for g in rounds if _parse(g["deadline"]) <= now]
    return (max(gone, key=lambda g: g["gameweek"]) if gone
            else min(rounds, key=lambda g: g["gameweek"]))


# The outer bound, not the expected one. A round normally settles within a
# couple of hours of the whistle and switches the fast cadence off by itself;
# this only stops a fixture FPL never marks finished — a postponement recorded
# oddly, say — from polling for the rest of the season.
SETTLE_WINDOW_HOURS = 24


def matches_in_progress(now=None):
    """A match is being played, or has been played and is not yet settled.

    The one question two different jobs need — how often to refresh the saved
    data, and whether to look for goals to notify about — so it is answered
    once, here, rather than twice with two windows that can disagree.

    It was a fixed 2.5 hours from kick-off, which was wrong in a way that only
    showed up in use. `finished` is the flag the boost and the table wait on,
    and FPL sets it some time *after* the whistle — often after that window
    had already closed. So the app watched the goals go in, stopped, and never
    saw the round settle: a boost sat on "still playing" until the next
    morning's refresh, hours after the match everyone had watched end.

    Waiting on the flag instead means the round turns the fast cadence off
    itself, at the moment there is actually nothing left to collect.
    """
    now = now or datetime.now(timezone.utc)
    for fixture in _read("pl_fixtures.json") or []:
        stamp = fixture.get("kickoff_time")
        if not stamp or fixture.get("finished"):
            continue
        kick = _parse(stamp)
        if kick <= now <= kick + timedelta(hours=SETTLE_WINDOW_HOURS):
            return True
    return False


# How long after a round's last kick-off to keep asking whether FPL has
# finalised it. They normally do so within a day or two of the last whistle;
# this is the outer bound, so a round they never mark cannot poll for ever.
FINALISE_WINDOW_HOURS = 96


def days_football(number, now=None):
    """Today's fixtures in a round, and whether they are all done.

    A gameweek is spread over a weekend and sometimes a Monday, so "the
    round is over" and "today's football is over" are different questions and
    the end-of-day summary needs the second one.

    Days are UTC, which is the same day as a kick-off in this country for
    every fixture the Premier League actually schedules — the latest finishes
    around 21:00 UTC. Counted in UTC anyway because every other time in this
    app is, and two clocks that agree except in March is worse than one.
    """
    now = now or datetime.now(timezone.utc)
    today = now.date()
    todays, done_in_round, in_round = [], 0, 0
    for fixture in _read("pl_fixtures.json") or []:
        if fixture.get("event") != number:
            continue
        in_round += 1
        if fixture.get("finished"):
            done_in_round += 1
        stamp = fixture.get("kickoff_time")
        if stamp and _parse(stamp).date() == today:
            todays.append(fixture)
    return {
        "fixtures": todays,
        "ids": {f.get("id") for f in todays},
        "all_finished": bool(todays) and all(f.get("finished") for f in todays),
        "played_in_round": done_in_round,
        "in_round": in_round,
    }


def awaiting_final_data(now=None):
    """A round whose football is over but whose numbers are not yet final.

    Between the last whistle and FPL's data check the scores are provisional:
    bonus is computed from live BPS, and their own settlement can still move
    a point or two. The live cadence stops at the whistle — correctly, there
    are no more goals to collect — and the daily job might not run until the
    next morning, so the round sat on provisional numbers for hours after FPL
    had finalised them.

    Returns the gameweek number to go back for, or None. Only rounds still
    inside `FINALISE_WINDOW_HOURS` of their last kick-off count, so a round
    FPL never marks checked stops being asked about.
    """
    now = now or datetime.now(timezone.utc)
    last_kick = {}
    for fixture in _read("pl_fixtures.json") or []:
        event, stamp = fixture.get("event"), fixture.get("kickoff_time")
        if not event or not stamp:
            continue
        kick = _parse(stamp)
        if event not in last_kick or kick > last_kick[event]:
            last_kick[event] = kick

    for path in gameweek_files():
        gw = json.loads(path.read_text())
        n = gw["gameweek"]
        # Already final, or still being played — neither is this job's business.
        if gw.get("data_checked") or not gw.get("finished"):
            continue
        end = last_kick.get(n)
        if end is None or now <= end + timedelta(hours=FINALISE_WINDOW_HOURS):
            return n
    return None


def _parse(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def deadline_state(gw):
    """Whether a gameweek is still open, and how long is left.

    The lock is the deadline itself — the same instant FPL uses — so there is
    never a question of whose clock is right.
    """
    if not gw or not gw.get("deadline"):
        return {"open": False, "reason": "no deadline on record", "seconds": 0}
    now = datetime.now(timezone.utc)
    closes = _parse(gw["deadline"])
    left = int((closes - now).total_seconds())
    return {
        "open": left > 0,
        "deadline": gw["deadline"],
        "seconds": max(0, left),
        "reason": None if left > 0 else "the deadline has passed",
    }


def current_club(player_id):
    """A player's club now, not on draft day.

    Squad entries carry the club a player was at when they were drafted, and
    that goes stale the moment anyone transfers — a defender listed at their
    old club is genuinely confusing when you're picking a team. The fetched
    player data is refreshed every gameweek, so it wins.
    """
    meta = _read("players.json") or {}
    club_id = (meta.get("player_clubs") or {}).get(str(player_id))
    return clubs().get(club_id, {}).get("short")


def refresh_clubs(squad):
    """Squad entries with their club brought up to date, and any doubt about
    whether they will play at all."""
    marks = availability()
    out = []
    for player in squad:
        now = current_club(player["id"])
        fresh = {**player, "club": now} if now else dict(player)
        mark = flag(marks.get(str(player["id"])))
        if mark:
            fresh["flag"] = mark
        out.append(fresh)
    return out


def squad_for(key):
    """A manager's fifteen, as drafted."""
    squads = _read("squads.json")
    if not squads:
        return []
    for team in squads["teams"]:
        if team["key"] == key:
            return refresh_clubs(team["squad"])
    return []


def suggest_for(key, gameweek, squad=None):
    """A plausible starting eleven for a manager who has never picked.

    Ranked on points from gameweeks already played, or on draft price before
    any football has happened. Never on hindsight — this only ever knows what
    a manager could have known before the deadline.
    """
    squad = squad if squad is not None else squad_for(key)
    if not squad:
        return [], []
    form = form_before(gameweek, load_positions())
    if not form:
        form = {p["id"]: p.get("price", 0) for p in squad}
    return suggest_lineup(squad, form)


@lru_cache(maxsize=1)
def _people(version):
    meta = _read("players.json") or {}
    return ({int(k): v for k, v in (meta.get("names") or {}).items()},
            {int(k): v for k, v in (meta.get("player_clubs") or {}).items()})


def player_names():
    """Every player id to their name, in one lookup.

    `current_club` re-reads the file on every call, which is fine for a squad
    of fifteen and wasteful for a page listing every goal in a round.
    """
    return _people(data_version())[0]


def player_clubs():
    """Every player id to their club id, in one lookup."""
    return _people(data_version())[1]


def clubs():
    """Premier League clubs, id -> name, from the fetched player data."""
    meta = _read("players.json") or {}
    return {int(k): v for k, v in (meta.get("clubs") or {}).items()}


@lru_cache(maxsize=8)
def _club_fixtures(gameweek, version):
    short = {cid: c.get("short", "") for cid, c in clubs().items()}
    out = {}
    for fx in _read("pl_fixtures.json") or []:
        if fx.get("event") != gameweek:
            continue
        for club, other, home in ((fx["team_h"], fx["team_a"], True),
                                  (fx["team_a"], fx["team_h"], False)):
            out.setdefault(club, []).append(
                {"opponent": short.get(other, "?"), "home": home})
    return out


def club_fixtures(gameweek):
    """Who each club plays in a round, and whether at home.

    A list per club, not one fixture: a club can have two in a double
    gameweek and none in a blank, and a manager picking a team needs to see
    both of those. Keyed by club id and cached on the data fingerprint, since
    the pick-team page asks for all fifteen at once.
    """
    return _club_fixtures(gameweek, data_version())


# What a suggestion can be built on, and how much each is worth. Kept as
# separate named signals rather than blended into one projected score: a
# number like "expected 4.7 points" would have to be invented from
# coefficients nobody agreed, and would read as authority it has not earned.
# A manager can weigh "he's injured" against "he has the better fixture"
# themselves — what they cannot do quickly is notice both.
CANT_PLAY = 3        # injured, suspended, or no fixture at all
FORM_EDGE = 1        # scoring more, lately
FIXTURE_EDGE = 1     # an easier opponent
UNDERLYING_EDGE = 1  # better expected-goal numbers per 90

# How much better one player's number has to be before it is worth saying.
# Below these, the two are the same to within the noise of a short season.
FORM_MARGIN = 1.5        # points per game
FIXTURE_MARGIN = 6       # places apart in the league table
XGI_MARGIN = 0.15        # expected goal involvements per 90


def _per90(stats, key):
    minutes = (stats or {}).get("minutes") or 0
    value = (stats or {}).get(key)
    if value is None or minutes < 90:
        return None
    return value * 90.0 / minutes


def _fixture_ease(player, table):
    """How kind this round's fixtures look, as an average league position.

    The opponent's position stands in for difficulty — 1st is the hardest
    afternoon anyone has, 20th the kindest — and home advantage is worth about
    two places. A blank is None rather than a number, because "no opponent" is
    not an easy opponent.
    """
    fixtures = player.get("fixtures") or []
    if not fixtures or not table:
        return None
    shorts = {c.get("short"): cid for cid, c in clubs().items()}
    places = []
    for fx in fixtures:
        opponent = shorts.get(fx.get("opponent"))
        if opponent is None:
            continue
        places.append(table.get(opponent, 10) + (2 if fx.get("home") else -2))
    return sum(places) / len(places) if places else None


def _cannot_play(player):
    """Why this player will not score at all this round, or None."""
    if not (player.get("fixtures") or []):
        return "no game this round"
    mark = player.get("flag")
    if mark and mark.get("level") == "red":
        return mark["why"].lower()
    return None


def suggestions(key, gameweek, lineups=None, transactions=None, config=None,
                limit=3):
    """Substitutions worth considering, each with the reason it is offered.

    Only ever suggestions. This compares four things a manager already has
    access to — who can play, recent scoring, who they face, and the
    expected-goal numbers underneath — and says where a bench player looks
    better than a starter on more of them than not. It is not a projection,
    and it does not know that a defender is being played out of position or
    that somebody has just been put on penalties.

    Every swap returned is legal: the eleven it produces still fits the
    formation rules, so nothing is offered that could not be made.
    """
    gw = next((g for g in calendar() if g["gameweek"] == gameweek), None)
    if gw is None:
        return {"swaps": [], "rounds": 0}

    squad = market(gameweek, None, transactions, config=config
                   )["squads"].get(key) or squad_for(key)
    if not squad:
        return {"swaps": [], "rounds": 0}
    squad = with_stats(with_fixtures(squad, gameweek))
    picked, bench, _how = effective_lineup(
        key, gameweek, merge_lineups(lineups), squad)
    if not picked:
        return {"swaps": [], "rounds": 0}

    by_id = {p["id"]: p for p in squad}
    picked = [by_id.get(p["id"], p) for p in picked]
    bench = [by_id.get(p["id"], p) for p in bench]
    table = league_table(_read("pl_fixtures.json") or [], gameweek)
    rounds = len(gameweek_files())

    swaps = []
    for coming in bench:
        if _cannot_play(coming):
            continue                      # no sense bringing on someone who can't
        for leaving in picked:
            eleven = [p for p in picked if p["id"] != leaving["id"]] + [coming]
            if legal_formation(eleven):
                continue                  # would break the shape
            weight, why, against = 0, [], 0

            blocked = _cannot_play(leaving)
            if blocked:
                weight += CANT_PLAY
                why.append(f"{leaving['name']} — {blocked}")

            out_form = (leaving.get("stats") or {}).get("form")
            in_form = (coming.get("stats") or {}).get("form")
            if out_form is not None and in_form is not None:
                if in_form - out_form >= FORM_MARGIN:
                    weight += FORM_EDGE
                    why.append(f"{in_form:g} a game lately against {out_form:g}")
                elif out_form - in_form >= FORM_MARGIN:
                    against += FORM_EDGE

            out_ease = _fixture_ease(leaving, table)
            in_ease = _fixture_ease(coming, table)
            if out_ease is not None and in_ease is not None:
                if in_ease - out_ease >= FIXTURE_MARGIN:
                    weight += FIXTURE_EDGE
                    why.append(f"{coming['name']} has the kinder fixture")
                elif out_ease - in_ease >= FIXTURE_MARGIN:
                    against += FIXTURE_EDGE

            # Underlying numbers, read the right way round by position: an
            # attacker wants goal involvements, a defender wants to not be
            # under the cosh. Only compared like for like.
            attack = coming["position"] in ("MID", "FWD")
            metric = ("expected_goal_involvements" if attack
                      else "expected_goals_conceded")
            out_p90 = _per90(leaving.get("stats"), metric)
            in_p90 = _per90(coming.get("stats"), metric)
            if (out_p90 is not None and in_p90 is not None
                    and leaving["position"] == coming["position"]):
                better = (in_p90 - out_p90) if attack else (out_p90 - in_p90)
                if better >= XGI_MARGIN:
                    weight += UNDERLYING_EDGE
                    why.append(f"{in_p90:.2f} to {out_p90:.2f} "
                               f"{'xGI' if attack else 'xGC'} per 90")
                elif -better >= XGI_MARGIN:
                    against += UNDERLYING_EDGE

            # One signal is only enough when it is that the starter cannot
            # play. Anything else needs a second to agree, and nothing is
            # offered when as much points the other way.
            if weight <= against or (weight < CANT_PLAY and len(why) < 2):
                continue
            swaps.append({"out": leaving, "in": coming,
                          "weight": weight - against, "why": why})

    # Best first, and never the same player twice — a bench of four cannot
    # replace six starters, and offering it as though it could is noise.
    swaps.sort(key=lambda s: (-s["weight"], s["out"]["name"]))
    used_in, used_out, kept = set(), set(), []
    for swap in swaps:
        if swap["in"]["id"] in used_in or swap["out"]["id"] in used_out:
            continue
        used_in.add(swap["in"]["id"])
        used_out.add(swap["out"]["id"])
        kept.append(swap)
        if len(kept) >= limit:
            break
    return {"swaps": kept, "rounds": rounds}


def needs_attention(key, gameweek, lineups=None, transactions=None,
                    config=None):
    """What in a manager's eleven is worth a look before the deadline.

    A pick rolls over until it is changed, so "you haven't picked" is not
    news and saying it every week is how a notification gets turned off. This
    is news: someone in the eleven who is injured, suspended or doubtful, or
    whose club has no fixture at all and will therefore score nothing.

    Deliberately about the team rather than about whether anyone touched it.
    A manager who picked on Tuesday and had a striker pull up on Thursday is
    exactly who this is for, and a check on "did you submit" would skip them.

    Returns short phrases, empty when there is nothing to say.
    """
    gw = next((g for g in calendar() if g["gameweek"] == gameweek), None)
    if gw is None:
        return []
    squad = market(gameweek, None, transactions, config=config
                   )["squads"].get(key) or squad_for(key)
    if not squad:
        return []
    squad = with_fixtures(squad, gameweek)
    picked, _bench, _how = effective_lineup(
        key, gameweek, merge_lineups(lineups), squad)
    if not picked:
        # The one case the old wording was right about: no eleven exists at
        # all, here or in any earlier round.
        return ["you haven't picked a team yet"]

    out = []
    for player in picked:
        mark = player.get("flag")
        if mark:
            out.append(f"{player['name']} — {mark['why'].lower()}")
        elif not player.get("fixtures"):
            # A blank gameweek scores nothing at all, which is worth as much
            # attention as an injury and is far easier to miss.
            out.append(f"{player['name']} has no game")
    return out


def with_fixtures(squad, gameweek):
    """A squad with each player's opponents for the round attached.

    `fixtures` is a list so a blank is an empty one and a double carries both.
    The page decides how to show that; the engine only says what it is.

    The club comes from `player_clubs`, not from the squad entry: an entry
    carries the club its player was at on draft night, so anyone who has moved
    since would be given their old club's fixture.
    """
    by_club = club_fixtures(gameweek)
    at = player_clubs()
    return [{**p, "fixtures": by_club.get(at.get(p["id"]), [])} for p in squad]


def boost_status(key, gameweek, drafted, used, declared=False):
    """What a boost is worth to this manager this week, and whether it's on.

    Everything a manager needs to decide with: which club, where they sit,
    what that band pays, how many uses are left, and why it might be refused.
    """
    # Every answer carries the same keys. A page that reads `left` on the
    # "no manager drafted" branch and got nothing rendered "of left", which is
    # what happens when only the happy path is fully populated.
    counts = {"declared": declared, "used": used,
              "total": BOOST_USES_PER_SEASON, "left": 0}

    entry = (drafted or {}).get(key)
    if not entry:
        return {**counts, "available": False,
                "why": "no manager drafted — the league hasn't assigned one yet"}

    club_id = entry["club"]
    club = clubs().get(club_id, {})
    sacked = entry.get("sacked_from")
    if sacked is not None and gameweek >= sacked:
        # None left to play, whatever is unspent — they went with the manager.
        return {**counts, "available": False, "club": club.get("name", "?"),
                "why": (f"your manager left {club.get('name', 'the club')} in "
                        f"gameweek {sacked} — the boost went with them")}

    fixtures = _read("pl_fixtures.json") or []
    table = league_table(fixtures, gameweek)
    position = table.get(club_id)
    settled = position is not None
    if not settled:
        from mechanics import NEUTRAL_POSITION
        position = NEUTRAL_POSITION

    left = BOOST_USES_PER_SEASON - used
    return {
        **counts,
        "left": left,
        "available": left > 0,
        "club": club.get("name", "?"),
        "short": club.get("short", ""),
        "position": position,
        "provisional_position": not settled,
        "pct": boost_pct(position),
        "why": None if left > 0 else
               f"all {BOOST_USES_PER_SEASON} boosts used this season",
    }


# ── Trades ─────────────────────────────────────────────────────────────────
def trade_problem(record, problems):
    """Why the engine refused to apply this trade, if it did.

    `trade_outcome` decides whether a trade is agreed — status, objections,
    the clock. Whether it can actually be *performed* is a different question
    and only `apply_transactions` can answer it: a manager may no longer own
    the player by the time the trade is reached, or the positions may not
    balance. Those two answers were never compared, so a trade the engine had
    thrown out still printed "done" while the squads correctly never moved,
    and the manager was left looking for a player nobody had sent.

    The engine writes one line per refusal, prefixed with the round and the
    pair. Two trades between the same pair in the same round can't be told
    apart, which is rare and still names the right reason.
    """
    prefix = (f"GW{record['gameweek']} trade "
              f"{record['proposer']}→{record['receiver']}: ")
    for p in problems or ():
        if p.startswith(prefix):
            return p[len(prefix):]
    return None


def trade_outcome(record, config=None):
    """What a trade's stored status actually means right now.

    A published points trade is neither done nor dead while its window is
    open: the league can still object. Rather than a scheduled job flipping
    rows at the deadline, the outcome is derived whenever anyone looks, so a
    trade is never in one state in the database and another on the page.
    """
    status = record["status"]
    if status != "published":
        return {"state": status, "open": False,
                "vetoes": len(record["vetoes"]), "needed": None}

    threshold = setting(config, "veto_threshold")
    target = next((g for g in calendar()
                   if g["gameweek"] == record["gameweek"]), None)
    # The objection window is the TRADE window, not the gameweek's. A trade
    # that only settles at kick-off delivers a player nobody can pick.
    window = trade_window(target, config) if target else {"open": False}
    count = len(record["vetoes"])

    if count >= threshold:
        return {"state": "vetoed", "open": False,
                "vetoes": count, "needed": threshold}
    if window["open"]:
        return {"state": "published", "open": True, "vetoes": count,
                "needed": threshold, "deadline": window.get("deadline")}
    # The window closed without enough objections, so it stands — and it stood
    # a day before kick-off, in time to be picked.
    # The window closed without enough objections, so it stands.
    return {"state": "accepted", "open": False, "vetoes": count,
            "needed": threshold}


def effective_trades(records, config=None):
    """Only the trades that actually happened, as engine transactions."""
    out = []
    for record in records:
        outcome = trade_outcome(record, config)
        if outcome["state"] != "accepted":
            continue
        out.append({
            "type": "trade", "gameweek": record["gameweek"],
            "from": record["proposer"], "to": record["receiver"],
            "players_out": record["players_out"],
            "players_in": record["players_in"],
            "points": record["points"],
            # Every trade here went through check_trade when it was proposed —
            # the same validator, with the same caps and the same head-to-head
            # rule. So the engine re-checks only that it is still possible,
            # not that it would be allowed under whatever the rules say today.
            "agreed": True,
        })
    return out


def check_trade(record, squads_at_gw, accumulated=None, received=0, config=None):
    """Why a proposed trade couldn't happen, or None.

    Calls the same validator the scoring uses, so a trade the app accepts can
    never be one the engine later refuses.
    """
    round_of = record.get("gameweek")
    return validate_trade({
        "from": record["proposer"], "to": record["receiver"],
        "players_out": record["players_out"],
        "players_in": record["players_in"],
        "points": record["points"],
        "vetoes": record.get("vetoes", []),
    }, squads_at_gw, accumulated=accumulated, received=received, config=config,
        opponent=opponents(round_of) if round_of is not None else None)


def _settle(gameweek, stored_trades=None, config=None, extra=None):
    """Run every transaction that counts and hand back squads and moves.

    `extra` is everything that isn't a trade — waiver runs, free-agency
    moves, boosts, bank spends. The caller decides what belongs in it, which
    is how the waiver run can be held back while it is still only claims.
    """
    base = _read("squads.json")
    if not base:
        return {}, [], []
    txs = effective_trades(stored_trades or [], config) + list(extra or [])
    if not txs:
        return ({t["key"]: refresh_clubs(t["squad"]) for t in base["teams"]}, [], [])
    squads, _, _, _, moves, problems = apply_transactions(
        base, txs, gameweek, opponents=opponents(), config=config)
    return {k: refresh_clubs(v) for k, v in squads.items()}, moves, problems


def squads_for_gameweek(gameweek, stored_trades=None, config=None, extra=None):
    """Everyone's fifteen as they stand for a gameweek.

    Trades always. Anything else the caller passes in `extra` — which is how
    a squad that won a waiver claim or a free agent shows the player it
    actually owns rather than the one it was dealt on draft night.
    """
    return _settle(gameweek, stored_trades, config, extra)[0]


def accumulated_points(key, gameweek, season_data):
    """What a manager had scored going into a gameweek — the offer cap."""
    total = 0
    for rnd in season_data.get("rounds", []):
        if rnd["gameweek"] >= gameweek:
            continue
        for m in rnd["matches"]:
            if m["home_key"] == key:
                total += m["home_score"]
            elif m["away_key"] == key:
                total += m["away_score"]
    return total


# ── The points bank ────────────────────────────────────────────────────────
def banks(transactions, drafted=None):
    """What every manager has banked, in one pass.

    `bank_status` answers for one manager and scores the whole season to do
    it, so asking it fourteen times to draw a list would score the season
    fourteen times. This is the same numbers from the same engine call.
    """
    base = _read("squads.json")
    if not base:
        return {}
    managers_arg = {k: {"club": v.get("club"), "sacked_from": v.get("sacked_from")}
                    for k, v in (drafted or {}).items()}
    _, _, _, bank, _, _ = apply_transactions(
        base, transactions, 38, managers=managers_arg, opponents=opponents())
    return bank


def bank_status(key, gameweek, transactions, drafted=None):
    """What a manager has banked, and what they've already declared to spend.

    The balance comes from the rules engine rather than a running total in a
    column, so it can never disagree with the trades that produced it — and a
    trade voted down leaves nothing behind.
    """
    base = _read("squads.json")
    if not base:
        return {"balance": 0, "spending": 0, "available": False,
                "why": "no squads yet"}

    # Everything up to but not including this gameweek settles the balance;
    # a spend declared for this round is what we're deciding about.
    earlier = [t for t in transactions
               if not (t.get("type") == "bank_use"
                       and t.get("gameweek") == gameweek
                       and t.get("team") == key)]
    managers_arg = {k: {"club": v.get("club"), "sacked_from": v.get("sacked_from")}
                    for k, v in (drafted or {}).items()}
    _, _, _, bank, _, problems = apply_transactions(
        base, earlier, 38, managers=managers_arg, opponents=opponents())

    spending = next((t.get("points", 0) for t in transactions
                     if t.get("type") == "bank_use"
                     and t.get("gameweek") == gameweek
                     and t.get("team") == key), 0)
    balance = bank.get(key, 0)
    return {
        "balance": balance,
        "spending": spending,
        "available": balance > 0 or spending > 0,
        "why": None if balance or spending else
               "nothing banked — points arrive by accepting a trade that "
               "carries them",
        "problems": [p for p in problems if key in p],
    }


# ── Waivers and free agency ────────────────────────────────────────────────
def waiver_deadline(gw, config=None):
    """When the waiver window shuts and the run happens.

    A fixed number of hours before the gameweek deadline, but never so early
    that it lands on top of the previous round: in a midweek double the two
    deadlines can be a day and a half apart, and taking 24 hours off the
    second would leave no waiver window at all. When the rounds are that
    close together the two windows split the gap between them instead.
    """
    if not gw or not gw.get("deadline"):
        return None
    closes = _parse(gw["deadline"])
    opens = closes - timedelta(hours=setting(config, "waiver_hours_before"))
    previous = [g for g in calendar()
                if g.get("deadline") and g["gameweek"] < gw["gameweek"]]
    if previous:
        last = _parse(max(previous, key=lambda g: g["gameweek"])["deadline"])
        opens = max(opens, last + (closes - last) / 2)
    return opens.isoformat(timespec="seconds")


def waiver_state(gw, config=None):
    """Which of a gameweek's two transfer windows is open, and for how long.

    Three phases. In `waivers` claims are collected and nothing has moved —
    they are still only claims. At the waiver deadline the run happens and
    `free_agency` opens: the pool is first come, first served until the
    gameweek deadline, and anyone dropped since the run is out of reach.
    After the gameweek deadline it is `closed`.
    """
    lock = deadline_state(gw)
    shuts = waiver_deadline(gw, config)
    if not shuts:
        return {**lock, "phase": "closed", "waiver_deadline": None,
                "waivers_open": False, "free_agency": False}
    now = datetime.now(timezone.utc)
    left = int((_parse(shuts) - now).total_seconds())
    if not lock["open"]:
        phase = "closed"
    elif left > 0:
        phase = "waivers"
    else:
        phase = "free_agency"
    return {
        **lock,
        "phase": phase,
        "waiver_deadline": shuts,
        "waivers_open": phase == "waivers",
        "free_agency": phase == "free_agency",
        # What the countdown on the page should be counting down to.
        "next_deadline": shuts if phase == "waivers" else lock.get("deadline"),
        "waiver_seconds": max(0, left),
    }


def trade_window(gw, config=None):
    """When trades can be made: the same window as waiver claims.

    Trades used to run to the gameweek deadline, which quietly meant a traded
    player could never play for the round he was traded for. A points trade is
    published for the league to object to and only settles when its window
    shuts — so with the gameweek deadline as the window, the player arrived in
    the squad at the very instant lineups locked. Straight swaps were barely
    better: agreed at 17:29 for a 17:30 deadline, with a minute to re-pick.

    Closing when waivers close puts a full day between a trade settling and
    the round starting, which is the whole point of doing it.
    """
    state = waiver_state(gw, config)
    return {
        "open": state["waivers_open"],
        "deadline": state["waiver_deadline"],
        "seconds": state.get("waiver_seconds", 0),
        "gameweek_deadline": state.get("deadline"),
        "phase": state["phase"],
        "reason": None if state["waivers_open"] else
                  ("the trade window has closed — it shuts when waivers do, so "
                   "that anyone you take can still be picked"),
    }


def trading_gameweek(config=None):
    """The round a manager can propose a trade for right now.

    Not the same question as `current_gameweek`, which answers "what am I
    picking a team for" and stays on this round until its deadline passes.
    The trade window shuts a day before that, so for the last 24 hours of
    every round the trades page was offering a round it would not accept a
    trade for — while telling the reader to propose for the next one and
    giving them no way to. Trading simply moves on when the window shuts.

    Falls back to the current round when nothing ahead is open, so the page
    always has a round to name and the closed notice still reads correctly.
    """
    here = current_gameweek()
    if here and trade_window(here, config)["open"]:
        return here
    later = [g for g in calendar()
             if here and g["gameweek"] > here["gameweek"]
             and trade_window(g, config)["open"]]
    return min(later, key=lambda g: g["gameweek"]) if later else here


def market(gameweek, stored_trades=None, transactions=None, season_data=None,
           config=None, for_manager=None):
    """The transfer market as it stands this second.

    One call, so that no two pages can disagree about who owns whom, who is
    available, and whether the run has happened yet. Returns the phase, every
    squad as it actually is now, the pool a manager may pick from, and the
    players frozen out of it until next round.

    `for_manager` is whose pool it is. The freeze is against everyone else, so
    a manager still sees the players they themselves let go — dropping the
    wrong man should cost a move to undo, not a week.
    """
    gw = next((g for g in calendar() if g["gameweek"] == gameweek), None)
    state = waiver_state(gw, config)
    txs = list(transactions or [])
    if state["phase"] == "waivers":
        # Held back deliberately: until the deadline these are claims, not
        # transfers, and showing them as settled would promise a squad the
        # run has not yet delivered.
        txs = [t for t in txs
               if not (t.get("type") == "waiver_run"
                       and t.get("gameweek") == gameweek)]
    squads, moves, problems = _settle(gameweek, stored_trades, config, txs)
    frozen = frozen_after(moves, gameweek, config)
    shut_out = {pid for pid, by in frozen.items() if by != for_manager}
    return {
        "gameweek": gameweek, "state": state, "squads": squads,
        "moves": [m for m in moves if m.get("gameweek") == gameweek],
        "frozen": frozen, "shut_out": shut_out,
        "pool": free_agents(gameweek, squads=squads, exclude=shut_out),
        "problems": problems,
    }


def standings_before(season_data, gameweek):
    """Where everyone stood going into a round: {key: place}.

    The table on /table counts every round it has, the one being played
    included, so it already moves as Saturday goes on. To say whether a
    result has moved somebody up or down you need the other half — the table
    as it was before that round — and the difference is the arrow.

    Sorted on the same key as the table itself, so the two cannot disagree
    about who is above whom. Empty before the first round, which is correct:
    nobody has a position to have moved from.
    """
    agg = {}
    for rnd in season_data.get("rounds") or []:
        if rnd["gameweek"] >= gameweek:
            continue
        for m in rnd["matches"]:
            for me, mine, theirs in ((m["home_key"], m["home_score"], m["away_score"]),
                                     (m["away_key"], m["away_score"], m["home_score"])):
                row = agg.setdefault(me, {"Pts": 0, "PF": 0, "PA": 0})
                row["PF"] += mine
                row["PA"] += theirs
                row["Pts"] += (WIN if mine > theirs
                               else DRAW if mine == theirs else 0)
    order = sorted(agg, key=lambda k: (-agg[k]["Pts"],
                                       -(agg[k]["PF"] - agg[k]["PA"]),
                                       -agg[k]["PF"]))
    return {key: place for place, key in enumerate(order, 1)}


def market_history(stored_trades=None, transactions=None, config=None,
                   upto=38):
    """Every move the league has made, and what it tells you about them.

    `market` answers "what does the board look like now" and scopes itself to
    one round. This is the season read back: who has been active, who was
    fought over, and who lost a race. The engine already records all of it —
    `process_waivers` reports a claim that lost and why — so this is the same
    log gathered rather than anything computed a second time.

    A claim that lost is as interesting as one that landed, and arguably more:
    two managers going for the same player is the only evidence the league
    has about who was actually wanted.
    """
    _, moves, _ = _settle(upto, stored_trades, config, list(transactions or []))

    rounds, wanted, tally = {}, {}, {}
    for move in moves:
        gw = move.get("gameweek")
        rounds.setdefault(gw, []).append(move)
        team, landed = move["team"], move.get("landed")
        seen = tally.setdefault(team, {"claims": 0, "landed": 0, "lost": 0,
                                       "free_agents": 0})
        if move.get("kind") == "free_agent":
            seen["free_agents"] += 1
        else:
            seen["claims"] += 1
            seen["landed" if landed else "lost"] += 1
        # Who was wanted, counted by the people who went for him rather than
        # by the number of claims: naming the same player twice in one week
        # is one manager wanting him, not two.
        add = move["add"]
        row = wanted.setdefault(add["id"], {**add, "by": set(), "won_by": None,
                                            "gameweeks": set()})
        row["by"].add(team)
        row["gameweeks"].add(gw)
        if landed:
            row["won_by"] = team

    contested = sorted(
        ({**row, "by": sorted(row["by"]), "chasing": len(row["by"]),
          "gameweeks": sorted(row["gameweeks"])}
         for row in wanted.values()),
        key=lambda r: (-r["chasing"], r["name"]))

    return {
        "rounds": [{"gameweek": gw, "moves": rounds[gw]}
                   for gw in sorted(rounds, reverse=True)],
        "by_manager": tally,
        "wanted": contested,
        # Only the ones somebody actually had to beat. Everything else is a
        # free agent nobody else asked for, which says nothing about demand.
        "fought_over": [r for r in contested if r["chasing"] > 1],
        "moves": len(moves),
    }


def frozen_detail(market_now):
    """The frozen players, named, so the pool can say why they are missing."""
    seen, out = set(), []
    for m in market_now["moves"]:
        pid = m["drop"]["id"]
        if pid in market_now["shut_out"] and pid not in seen:
            seen.add(pid)
            out.append({**m["drop"], "by": m["team"],
                        "how": "the waiver run" if m.get("kind") == "waiver"
                               else "free agency"})
    return out


def free_agents(gameweek, stored_trades=None, squads=None, exclude=None):
    """Players nobody owns, with their name, position and club.

    `squads` short-circuits the ownership lookup when the caller has already
    settled them; `exclude` drops anyone frozen for the rest of the gameweek.
    """
    if squads is None:
        squads = squads_for_gameweek(gameweek, stored_trades)
    owned = {p["id"] for squad in squads.values() for p in squad}
    owned |= set(exclude or ())
    meta = _read("players.json") or {}
    positions = {int(k): v for k, v in (meta.get("positions") or {}).items()}
    names = meta.get("names") or {}
    player_clubs = {int(k): v for k, v in (meta.get("player_clubs") or {}).items()}
    club_names = clubs()
    POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}

    out = []
    for pid, element_type in positions.items():
        if pid in owned:
            continue
        out.append({
            "id": pid,
            "name": names.get(str(pid), f"#{pid}"),
            "position": POS.get(element_type, "?"),
            "club": club_names.get(player_clubs.get(pid), {}).get("short", ""),
        })
    return out


def waiver_order(gameweek, season_data):
    """Standings going into a gameweek, best first — waivers snake from the
    bottom of this list upwards."""
    table = season_data.get("table") or []
    ranked = [r["key"] for r in table]
    return ranked


def run_waivers(gameweek, claims, stored_trades=None, season_data=None):
    """Resolve a gameweek's claims exactly as the rules engine would.

    Used to show managers what would happen if the run went now, and by the
    scoring once the deadline has passed — the same function either way, so
    the preview cannot promise something the real run won't deliver.
    """
    squads = squads_for_gameweek(gameweek, stored_trades)
    order = waiver_order(gameweek, season_data or {}) or sorted(squads)
    results, problems = process_waivers(claims, squads, order)
    return {"results": results, "problems": problems, "order": order,
            "squads": squads}


# ── Player statistics ──────────────────────────────────────────────────────
# What a manager judges a claim on. `sum` accumulates across gameweeks;
# `last` takes the most recent round only.
METRICS = [
    ("total_points",  "Pts",      "sum",  "Points this season"),
    ("event_points",  "GW",       "last", "Points last gameweek"),
    ("form",          "Form",     "form", "Average points over recent gameweeks"),
    ("minutes",       "Mins",     "sum",  "Minutes played"),
    ("starts",        "Starts",   "sum",  "Games started"),
    ("goals_scored",  "Goals",    "sum",  "Goals scored"),
    ("assists",       "Assists",  "sum",  "Assists"),
    ("clean_sheets",  "CS",       "sum",  "Clean sheets"),
    ("bonus",         "Bonus",    "sum",  "Bonus points"),
    ("defensive_contribution", "DefCon", "sum", "Defensive contributions"),
    ("expected_goals", "xG",      "sum",  "Expected goals"),
    ("expected_assists", "xA",    "sum",  "Expected assists"),
    ("expected_goal_involvements", "xGI", "sum", "Expected goal involvements"),
    ("expected_goals_conceded", "xGC", "sum", "Expected goals conceded"),
    ("creativity",    "Creat",    "sum",  "Creativity"),
    ("influence",     "Infl",     "sum",  "Influence"),
    ("threat",        "Threat",   "sum",  "Threat"),
    ("ict_index",     "ICT",      "sum",  "ICT index"),
]

FORM_GAMEWEEKS = 4


@lru_cache(maxsize=4)
def _player_stats(version):
    """Season totals per player, aggregated from the saved gameweeks.

    A metric the fetched data never carried comes back as None rather than
    zero. The difference matters: nought minutes is a fact about a player,
    while a missing expected-goals column is a fact about our data, and
    sorting on it as though it were nought would quietly rank everyone equal.
    """
    files = gameweek_files()
    totals, seen, points_by_gw = {}, {}, {}

    for path in files:
        gw = json.loads(path.read_text())
        n = gw["gameweek"]
        for el in gw["elements"]:
            pid = el["id"]
            stats = el.get("stats") or {}
            row = totals.setdefault(pid, {})
            present = seen.setdefault(pid, set())
            for key, _, how, _ in METRICS:
                if how == "sum":
                    value = stats.get(key)
                    if value is None:
                        continue
                    present.add(key)
                    row[key] = round(row.get(key, 0) + float(value), 2)
            points_by_gw.setdefault(pid, {})[n] = stats.get("total_points")

    latest = max((int(f.stem[2:]) for f in files), default=None)
    for pid, row in totals.items():
        history = points_by_gw.get(pid, {})
        row["event_points"] = history.get(latest)
        recent = [history[g] for g in sorted(history)[-FORM_GAMEWEEKS:]
                  if history.get(g) is not None]
        row["form"] = round(sum(recent) / len(recent), 1) if recent else None
        for key, _, how, _ in METRICS:
            if how == "sum" and key not in seen.get(pid, set()):
                row[key] = None
    return totals


def player_stats():
    return _player_stats(data_version())


def available_metrics():
    """Which metrics the data actually supports, so the page offers no column
    that would be blank for everyone."""
    stats = player_stats()
    if not stats:
        return [m for m in METRICS if m[2] != "sum"]
    have = set()
    for row in stats.values():
        have |= {k for k, v in row.items() if v is not None}
    return [m for m in METRICS if m[0] in have]


def free_agent_pool(gameweek, stored_trades=None, squads=None, exclude=None):
    """Free agents with their season numbers attached."""
    return with_stats(free_agents(gameweek, stored_trades, squads, exclude))


def with_stats(players):
    """The same season numbers the pool carries, for any list of players.

    A manager deciding who to claim is really deciding who to drop, and that
    comparison only works if both sides of it are measured the same way.
    """
    stats = player_stats()
    marks = availability()
    out = []
    for player in players:
        row = {**player, "stats": stats.get(player["id"], {})}
        mark = flag(marks.get(str(player["id"])))
        if mark:
            row["flag"] = mark
        out.append(row)
    return out


# ── One team's gameweek ────────────────────────────────────────────────────
# What a match report calls out, in the order it reads them. FPL publishes
# no timestamps for any of it, so these can be attributed and counted but
# never timed: there is no minute to print beside a goal.
MATCH_EVENTS = [
    ("goals_scored", "Goal", "Goals"),
    ("assists", "Assist", "Assists"),
    ("penalties_saved", "Penalty saved", "Penalties saved"),
    ("own_goals", "Own goal", "Own goals"),
    ("penalties_missed", "Penalty missed", "Penalties missed"),
    ("red_cards", "Red card", "Red cards"),
]

# The facing block of match statistics. The old screens this copies carried
# shots, corners, fouls and offsides; FPL publishes none of the four, so
# these are the ten things it does publish that a manager would actually
# read. Each is the eleven's total, which is why minutes can reach 990.
MATCH_TALLY = [
    ("Goals", ("goals_scored",), 0),
    ("Assists", ("assists",), 0),
    ("Expected goals", ("expected_goals",), 1),
    ("Expected assists", ("expected_assists",), 1),
    ("Saves", ("saves",), 0),
    ("Tackles", ("tackles",), 0),
    ("Blocks and interceptions", ("clearances_blocks_interceptions",), 0),
    ("Bonus points", ("bonus",), 0),
    ("Bookings", ("yellow_cards", "red_cards"), 0),
    ("Minutes played", ("minutes",), 0),
]


def _round_fixtures(gameweek):
    """The round's Premier League matches, earliest kick-off first."""
    return sorted((f for f in _read("pl_fixtures.json") or []
                   if f.get("event") == gameweek and f.get("kickoff_time")),
                  key=lambda f: f["kickoff_time"])


def match_centre(gameweek, key, lineups=None, transactions=None, drafted=None,
                 names=None, season_data=None):
    """One head-to-head match, read two ways.

    The same round a manager's own page shows, but for both sides at once:
    every player and what they scored, and separately the things they
    actually did — goals, assists, the red card that cost somebody.

    Nothing here is computed twice. The elevens and their points come from
    `team_gameweek`, which is what the table was scored from, and the events
    are read off the same stored round. So the two tabs cannot disagree with
    each other, nor with the score at the top.
    """
    whole = season_data or season()
    rnd = next((r for r in whole.get("rounds") or []
                if r["gameweek"] == gameweek), None)
    if not rnd:
        return None
    fixture = next((m for m in rnd["matches"]
                    if key in (m["home_key"], m["away_key"])), None)
    if not fixture:
        return None

    path = DATA / f"gw{gameweek:02d}.json"
    stats, played_in = {}, {}
    if path.exists():
        for el in json.loads(path.read_text())["elements"]:
            stats[el["id"]] = el.get("stats") or {}
            played_in[el["id"]] = el.get("fixture_ids") or []

    def side(team_key):
        detail = team_gameweek(team_key, gameweek, lineups, transactions,
                               drafted, names=names)
        if not detail:
            return None
        eleven = [p for _, players in detail["lines"] for p in players]
        done = []
        for player in eleven:
            s = stats.get(player["id"]) or {}
            for field, one, many in MATCH_EVENTS:
                n = s.get(field) or 0
                if n > 0:
                    done.append({**player, "what": one if n == 1 else many,
                                 "count": n, "kind": field})
        order = [f for f, _, _ in MATCH_EVENTS]
        done.sort(key=lambda e: (order.index(e["kind"]), -e["count"], e["name"]))

        counted = []
        for _label, fields, dp in MATCH_TALLY:
            run = sum(float((stats.get(p["id"]) or {}).get(f) or 0)
                      for p in eleven for f in fields)
            counted.append(round(run, dp) if dp else int(run))
        return {**detail, "eleven": eleven, "events": done, "counted": counted}

    home, away = side(fixture["home_key"]), side(fixture["away_key"])
    if not home or not away:
        return None

    # Momentum: how the last matches to finish went, which is as close to
    # "the last five minutes" as data with no clock in it can get. Players
    # with two fixtures in a round are left out of it — their points cannot
    # be split between the two without inventing the share.
    fixtures = _round_fixtures(gameweek)
    done_fx = [f for f in fixtures if f.get("finished")]
    momentum = None
    if done_fx:
        last = done_fx[-1]["kickoff_time"]
        slot = {f["id"] for f in done_fx if f["kickoff_time"] == last}
        take = lambda s: sum(p["points"] for p in s["eleven"]
                             if len(played_in.get(p["id"]) or []) == 1
                             and played_in[p["id"]][0] in slot)
        h, a = take(home), take(away)
        if h or a:
            momentum = {"at": last, "matches": len(slot), "home": h, "away": a,
                        "home_share": round(100 * h / (h + a)),
                        "away_share": 100 - round(100 * h / (h + a))}

    # The two sides' totals set against each other, the way the old screens
    # set shots against shots. `share` is only for drawing the little bar
    # behind each row; where neither side did any of it there is nothing to
    # divide, so both sit at half.
    tally = []
    for i, (label, _fields, dp) in enumerate(MATCH_TALLY):
        h, a = home["counted"][i], away["counted"][i]
        both = h + a
        tally.append({
            "label": label, "home": h, "away": a,
            "share": round(100 * h / both) if both else 50,
            "lead": "home" if h > a else "away" if a > h else None,
        })

    return {
        "gameweek": gameweek, "name": rnd.get("name"), "state": rnd.get("state"),
        "home": home, "away": away,
        "home_score": fixture["home_score"], "away_score": fixture["away_score"],
        "played": sum(1 for f in fixtures if f.get("finished")),
        "of": len(fixtures),
        "momentum": momentum, "tally": tally,
        "deadline": rnd.get("deadline"),
        "average": rnd.get("average"), "high": rnd.get("high"),
    }


def team_gameweek(key, gameweek, lineups=None, transactions=None, drafted=None,
                  names=None):
    """How a team's round actually went, player by player.

    The same eleven the scoring used, with each player's points, the
    substitutions that were made for them, and whatever the boost and the bank
    added on top — so the total on this page and the total in the table are
    the same number arrived at the same way.
    """
    path = DATA / f"gw{gameweek:02d}.json"
    if not path.exists():
        return None
    gw = json.loads(path.read_text())
    positions = load_positions()
    squads_base = _read("squads.json")
    if not squads_base:
        return None

    points = {}
    for el in gw["elements"]:
        pos = positions.get(el["id"])
        if pos is not None:
            points[el["id"]] = score_entry(el, pos)
    minutes = minutes_from_gameweek(gw)

    transactions = transactions or []
    drafted = drafted or {}
    managers_arg = {k: {"club": v.get("club"), "sacked_from": v.get("sacked_from")}
                    for k, v in drafted.items()}
    squads, adjustments, boost_log, _, _, _ = apply_transactions(
        squads_base, transactions, gameweek, managers=managers_arg,
        opponents=opponents())
    roster = squads.get(key) or next(
        (t["squad"] for t in squads_base["teams"] if t["key"] == key), [])
    if not roster:
        # No such manager. The caller turns this into a 404 rather than an
        # empty pitch that looks like a team who scored nothing.
        return None
    roster = refresh_clubs(roster)

    # The same basis the table uses: real submissions laid over the committed
    # placeholder. Reading the database alone would fall back to a best-XI
    # here while the table used the placeholder, and the two pages would show
    # different totals for the same round.
    picked, bench, source = effective_lineup(
        key, gameweek, merge_lineups(lineups or {}), roster)
    if not picked:
        total, _, picked = best_xi(roster, points)
        bench = [p for p in roster if p not in picked]
        source = "best available"
    # Held back until the last whistle, same as the table. A round still being
    # played would otherwise show a manager substitutions that are going to
    # change, or undo themselves entirely when the Monday game kicks off.
    settled = round_is_over(gw)
    final_xi, subs = apply_autosubs(picked, bench, minutes, settled)
    swapped_in = {on["id"] for _, on in subs}
    swapped_out = {off["id"] for off, _ in subs}

    def card(player, played=True):
        return {**player, "points": points.get(player["id"], 0),
                "minutes": minutes.get(player["id"], 0),
                "came_on": player["id"] in swapped_in,
                "went_off": player["id"] in swapped_out}

    xi_total = sum(points.get(p["id"], 0) for p in final_xi)

    # Everyone in the fifteen who didn't play for you: the bench that stayed
    # there, then the starters an autosub took off. A player who was replaced
    # otherwise disappears from the page entirely, which reads as a bug — and
    # their points are the ones genuinely left unused.
    sat_out = ([p for p in bench if p["id"] not in swapped_in]
               + [p for p in picked if p["id"] in swapped_out])

    boost = None
    if (gameweek, key) in {(b["gameweek"], b["team"]) for b in boost_log}:
        club = (drafted.get(key) or {}).get("club")
        if club is not None:
            gained, detail = boost_value(xi_total, club, gameweek,
                                         _read("pl_fixtures.json") or [])
            boost = {"points": gained,
                     "club": clubs().get(club, {}).get("name"), **detail}

    adjustment = adjustments.get(gameweek, {}).get(key, 0)
    lines = {}
    for player in final_xi:
        lines.setdefault(player["position"], []).append(card(player))

    names = team_names(squads_base["teams"], names)
    return {
        "key": key, "team": names.get(key, key), "gameweek": gameweek,
        "state": state(gw), "source": source,
        "lines": [(pos, lines.get(pos, [])) for pos in ("GK", "DEF", "MID", "FWD")],
        "bench": [card(p) for p in sat_out],
        "subs": [{"off": off["name"], "on": on["name"],
                  "points": points.get(on["id"], 0)} for off, on in subs],
        "xi_total": xi_total,
        "boost": boost,
        "adjustment": adjustment,
        "total": xi_total + (boost["points"] if boost else 0) + adjustment,
        "bench_points": sum(points.get(p["id"], 0) for p in sat_out),
    }


# ── One player ─────────────────────────────────────────────────────────────
def player_detail(player_id, ahead=5, names=None):
    """Everything worth knowing about a player, for the popup.

    A headline of the season so far, what they did in each gameweek, and who
    they play next — the three things a manager weighs before starting someone
    or claiming them.
    """
    meta = _read("players.json") or {}
    positions = {int(k): v for k, v in (meta.get("positions") or {}).items()}
    if player_id not in positions:
        return None
    POS = {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}
    club_id = (meta.get("player_clubs") or {}).get(str(player_id))
    club_names = clubs()

    history = []
    for path in gameweek_files():
        gw = json.loads(path.read_text())
        entry = next((e for e in gw["elements"] if e["id"] == player_id), None)
        if entry is None:
            continue
        stats = entry.get("stats") or {}
        history.append({
            "gameweek": gw["gameweek"],
            "points": score_entry(entry, positions[player_id]),
            "breakdown": entry_breakdown(entry, positions[player_id]),
            "minutes": stats.get("minutes") or 0,
            "goals": stats.get("goals_scored") or 0,
            "assists": stats.get("assists") or 0,
            "clean_sheet": bool(stats.get("clean_sheets")),
            "bonus": stats.get("bonus") or 0,
            "defcon": stats.get("defensive_contribution"),
            "xg": stats.get("expected_goals"),
            "xa": stats.get("expected_assists"),
            "opponent": None, "home": None,
        })

    # Who they played, and who they play next.
    fixtures = _read("pl_fixtures.json") or []
    played = {h["gameweek"] for h in history}
    upcoming = []
    for fx in sorted((f for f in fixtures if f.get("event")),
                     key=lambda f: (f["event"], f.get("kickoff_time") or "")):
        if club_id not in (fx["team_h"], fx["team_a"]):
            continue
        home = fx["team_h"] == club_id
        other = fx["team_a"] if home else fx["team_h"]
        row = {"gameweek": fx["event"], "home": home,
               "opponent": club_names.get(other, {}).get("short", "?")}
        if fx["event"] in played:
            for h in history:
                if h["gameweek"] == fx["event"]:
                    h["opponent"], h["home"] = row["opponent"], home
        elif not fx["finished"] and len(upcoming) < ahead:
            upcoming.append(row)

    totals = player_stats().get(player_id, {})
    owner = None
    squads = _read("squads.json") or {"teams": []}
    called = team_names(squads["teams"], names)
    for team in squads["teams"]:
        if any(p["id"] == player_id for p in team["squad"]):
            owner = called.get(team["key"], team["key"])

    return {
        "id": player_id,
        "name": (meta.get("names") or {}).get(str(player_id), f"#{player_id}"),
        "position": POS.get(positions[player_id], "?"),
        "club": club_names.get(club_id, {}).get("name", ""),
        "club_short": club_names.get(club_id, {}).get("short", ""),
        "flag": flag(availability(player_id)),
        "owner": owner,
        "totals": totals,
        "history": history,
        "upcoming": upcoming,
        "best": max((h["points"] for h in history), default=None),
    }
