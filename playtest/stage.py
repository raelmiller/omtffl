#!/usr/bin/env python3
"""A throwaway copy of the league, with a deadline you can set.

A playtest has to be allowed to do the things a playtest is for — drop the
wrong player, save a team, miss a deadline — so it must never touch the
working database. This builds a sandbox instead:

  * the database is a COPY, in a scratch directory, thrown away afterwards;
  * the data is the real season, read-only, with ONE file overlaid;
  * that one file is the fixture list, and overlaying it is how the clock
    gets set.

Why the fixture list is the clock. A gameweek's deadline is its earliest
kickoff minus ninety minutes (`engine.DEADLINE_BEFORE_KICKOFF`), read from
`pl_fixtures.json` through `engine._source`, which prefers the overlay
directory over the image. So shifting one round's kickoffs puts its deadline
wherever you want it, and the app believes it completely — no patched clock,
no injected time, no test-only branch in the app. The same file is in
`engine.WATCHED`, so rewriting it mid-run invalidates the cache and the next
request sees the new deadline. That is what lets a persona be holding the
team sheet when the deadline goes by.

    python3 playtest/stage.py --prepare --minutes 2
    python3 playtest/stage.py --prepare --minutes 360 --dir /tmp/pt

`--prepare` writes `stage.json` (where the sandbox is, who the managers are,
what the deadline now says) and exits, which is how `play.mjs` uses it.
Without it, the app is served on `--port` until interrupted.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "season-app"
SHADOW_DATA = ROOT / "shadow" / "data"
DEADLINE_BEFORE_KICKOFF = timedelta(minutes=90)


def stage(target_dir: Path, minutes: float, gameweek: int | None):
    """Build the sandbox. Returns the manifest."""
    target_dir.mkdir(parents=True, exist_ok=True)
    live = target_dir / "live"
    live.mkdir(exist_ok=True)

    # The database is copied rather than created, because an empty one proves
    # nothing: the whole point is to walk the app as a real manager with a
    # real squad. Managers are seeded from squads.json on first connect, so a
    # copy that has none still ends up with all fourteen.
    db_path = target_dir / "matchweek.db"
    working = APP / "matchweek.db"
    if working.exists():
        shutil.copy2(working, db_path)

    fixtures = json.loads((SHADOW_DATA / "pl_fixtures.json").read_text())
    rounds = sorted({f["event"] for f in fixtures if f.get("event")})
    if gameweek is None:
        # The round the app would have you picking for: the earliest whose
        # deadline is still ahead. Shifting any other round would set a
        # deadline nobody is looking at.
        now = datetime.now(timezone.utc)
        ahead = []
        for ev in rounds:
            kicks = [f["kickoff_time"] for f in fixtures
                     if f.get("event") == ev and f.get("kickoff_time")]
            if not kicks:
                continue
            due = _parse(min(kicks)) - DEADLINE_BEFORE_KICKOFF
            if due > now:
                ahead.append(ev)
        gameweek = ahead[0] if ahead else rounds[-1]

    kicks = [f["kickoff_time"] for f in fixtures
             if f.get("event") == gameweek and f.get("kickoff_time")]
    if not kicks:
        sys.exit(f"gameweek {gameweek} has no kickoff times to shift")

    # Move the whole round by one offset, so the fixtures stay in the order
    # and spacing they really had. Only the earliest one sets the deadline,
    # but a round whose matches had been scattered across the shift would
    # read as nonsense on any page that lists them.
    wanted = (datetime.now(timezone.utc)
              + timedelta(minutes=minutes) + DEADLINE_BEFORE_KICKOFF)
    delta = wanted - _parse(min(kicks))
    for f in fixtures:
        if f.get("event") == gameweek and f.get("kickoff_time"):
            f["kickoff_time"] = _stamp(_parse(f["kickoff_time"]) + delta)
    (live / "pl_fixtures.json").write_text(json.dumps(fixtures))

    env = {
        "DB_PATH": str(db_path),
        # Set explicitly, never left to default: with no LIVE_DATA_DIR the
        # app prefers a mounted /data volume, and on a machine that has one
        # the overlay below would never be read at all.
        "LIVE_DATA_DIR": str(live),
    }
    os.environ.update(env)

    # Imported only now: app.db reads DB_PATH and app.engine reads
    # LIVE_DATA_DIR at import, so importing either earlier would bind the
    # real ones and the sandbox would be a lie.
    sys.path.insert(0, str(APP))
    from app import db, engine                              # noqa: E402

    db.init()
    managers = [{"key": m["key"], "team": m["team"], "token": m["token"]}
                for m in db.managers()]

    gw = next((g for g in engine.calendar() if g["gameweek"] == gameweek), None)
    lock = engine.deadline_state(gw)
    market = engine.market(gameweek, db.trades(), db.transactions())

    return {
        "dir": str(target_dir),
        "db": str(db_path),
        "live": str(live),
        "fixtures": str(live / "pl_fixtures.json"),
        "env": env,
        "gameweek": gameweek,
        "deadline": gw and gw.get("deadline"),
        "seconds_left": lock["seconds"],
        "phase": market["state"]["phase"],
        "free_agency": bool(market["state"]["free_agency"]),
        "managers": managers,
    }


def set_deadline(manifest: dict, minutes: float):
    """Move the staged round's deadline, on a sandbox that is already running.

    The app re-reads the fixture file and re-fingerprints it on the next
    request, so this takes effect without a restart.

    Reach for it with care. A page already open keeps the deadline it was
    rendered with in its own markup, so its countdown goes on counting to the
    old one — a staleness this introduced, not one the app has. To watch a
    manager be overtaken by a deadline, stage it close and WAIT for it; move
    it only to set up a state a fresh page load should then find.
    """
    path = Path(manifest["fixtures"])
    fixtures = json.loads(path.read_text())
    gameweek = manifest["gameweek"]
    kicks = [f["kickoff_time"] for f in fixtures
             if f.get("event") == gameweek and f.get("kickoff_time")]
    wanted = (datetime.now(timezone.utc)
              + timedelta(minutes=minutes) + DEADLINE_BEFORE_KICKOFF)
    delta = wanted - _parse(min(kicks))
    for f in fixtures:
        if f.get("event") == gameweek and f.get("kickoff_time"):
            f["kickoff_time"] = _stamp(_parse(f["kickoff_time"]) + delta)
    path.write_text(json.dumps(fixtures))
    return _stamp(wanted - DEADLINE_BEFORE_KICKOFF)


def _parse(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _stamp(when: datetime) -> str:
    return when.astimezone(timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--minutes", type=float, default=2,
                    help="minutes from now until the staged deadline")
    ap.add_argument("--gameweek", type=int, default=None,
                    help="which round to stage (default: the one in play)")
    ap.add_argument("--dir", default=None, help="sandbox directory")
    ap.add_argument("--port", type=int, default=8137)
    ap.add_argument("--prepare", action="store_true",
                    help="write stage.json and exit, without serving")
    ap.add_argument("--move-deadline", type=float, default=None,
                    help="move a prepared sandbox's deadline, in minutes")
    args = ap.parse_args()

    target = Path(args.dir) if args.dir else Path(
        tempfile.mkdtemp(prefix="omtffl-playtest-"))

    if args.move_deadline is not None:
        manifest = json.loads((target / "stage.json").read_text())
        print(set_deadline(manifest, args.move_deadline))
        return

    manifest = stage(target, args.minutes, args.gameweek)
    manifest["port"] = args.port
    manifest["base_url"] = f"http://127.0.0.1:{args.port}"
    (target / "stage.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps({k: v for k, v in manifest.items() if k != "managers"},
                     indent=2))
    print(f"{len(manifest['managers'])} managers, stage.json in {target}")

    if args.prepare:
        return

    import uvicorn
    os.chdir(APP)
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port,
                log_level="warning")


if __name__ == "__main__":
    main()
