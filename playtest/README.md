# Playtest

Walks the app as a manager would, on a phone, and writes down what happened.

This is not the test suite. `shadow/` proves the rules are right and
`season-app/test_app.py` proves the web layer agrees with them; both are
example-based, which means both only cover what somebody thought of. This
covers a different gap: the things a manager does that nobody sits down to
test, because testing happens in a quiet moment and these do not.

```bash
node playtest/play.mjs                 # every persona
node playtest/play.mjs deadline-rush   # one of them
```

Findings and screenshots land in `playtest/out/report.md`, which is not
committed. A full run takes a few minutes, most of it one persona waiting
for a real deadline to go past.

## Two kinds of finding, kept apart

**BROKEN** — the app allowed something the rules forbid, or refused
something they allow. Checkable, and the model gets no say in it: a rule
either held or it did not. Each one belongs in `season-app/test_app.py` as
an assertion, and then it gets fixed.

**FRICTION** — it worked, but getting there was harder than it should be.
An opinion, and the thing forming it is a poor proxy for a real manager: it
never skims, never mis-taps, never arrives annoyed, and reads fine print
nobody reads. So it over-finds things no one would notice, and under-finds
the thing that actually matters, which is a manager quietly failing at
something and never mentioning it. These go on a list for a person to
judge. Nothing should fix one on the harness's say-so.

## The personas

Each is a brief, not a script: a goal and a situation, with the steps
written out because a browser needs them to be.

| Persona | What they are for |
|---|---|
| `deadline-rush` | Picks a team with two minutes left, then is thirty seconds too slow. Does the app tell them the clock is running, and is a save after the deadline refused in a way they can see? |
| `undo-mistake` | Drops the wrong player in free agency. Can they get him back, can anyone else take him first, and does the app tell them either? |

## The sandbox

`stage.py` builds a throwaway copy before every persona and throws it away
after. Nothing touches the working database.

* **The database** is a copy of `season-app/matchweek.db`, in a scratch
  directory. Managers are seeded from the real roster, so the personas play
  with real squads.
* **The data** is the real season, read-only, with one file overlaid.
* **The clock** is that file. A gameweek's deadline is its earliest kickoff
  minus ninety minutes, read from `pl_fixtures.json` through the overlay
  directory the app already prefers — so shifting one round's kickoffs puts
  the deadline wherever a persona needs it, with no patched clock, no
  injected time, and no test-only branch anywhere in the app.

A deadline can also be moved while the app is running (`stage.py
--move-deadline`), but a persona that wants to be overtaken by one should
stage it close and **wait**. A page already open holds the deadline it was
rendered with, so moving it leaves that page's countdown counting to the
old one — a staleness the harness introduced rather than one the app has.
That mistake was made once here already, and it produced a confident
finding about a stale clock that was entirely the harness's own.

## Adding a persona

Drop a module in `personas/`, add its name to `PERSONAS` in `play.mjs`:

```js
export default {
  id: "never-played-fpl",
  name: "The one who has never played FPL",
  brief: "...",
  minutes: 90,          // where the deadline is staged, in minutes from now
  async run(ctx) { ... },
};
```

`ctx` gives you `page` (Playwright, at iPhone size), `signIn(key)`,
`openAs(key)` for a second manager in their own browser, `tap(locator, what)`
which counts taps because taps are the currency of a phone, `shot(label)`,
`aboveFold(locator)`, `note(text)`, and `broken(...)` / `friction(...)`.

Two habits worth keeping. Read the page's own embedded data (`#squad-data`,
`#free-data`) rather than scraping its tables, so a persona tests the app
rather than your scraping. And read text twice — `innerText` for what is on
screen and `textContent` for the whole document — because this app folds its
explainers away behind info icons, and wording a manager cannot see is not
wording they have been given. Counting hidden text as said invents a
kindness they never receive; counting it as missing invents a bug.

## What this does not do

It does not decide whether the rules are good ones — `shadow/stress_trades.py`
does that. It does not know what a real manager would fail to notice. And it
is no substitute for sitting with one while they use it and saying nothing;
twenty minutes of that finds more than a hundred runs of this, because it
tells you what they do not ask.
